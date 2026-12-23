package jwks

import (
	"bytes"
	"crypto"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"time"
)

const (
	// jwsSegments is the number of dot-separated parts of a compact JWS.
	jwsSegments = 3
	// jwsSeparator splits the header, payload, and signature segments of a
	// compact JWS.
	jwsSeparator = "."
	// maxClaimTimeSeconds bounds a Unix-second time claim far past any real
	// date and far below where time.Unix overflows int64 and wraps a far-future
	// nbf into the past (matching claimTimeMax in
	// a2a/lib/identitytoken/identitytoken.go).
	maxClaimTimeSeconds = 1e12
)

var (
	jsonNullBytes = []byte("null")

	// ErrTokenTooLarge means the compact JWS exceeds the caller's byte bound.
	ErrTokenTooLarge = errors.New("token exceeds maximum size")
	// ErrMalformedToken means the raw string does not have three non-empty
	// base64url dot-separated segments.
	ErrMalformedToken = errors.New("token is not a compact JWS")
	// ErrInvalidHeader means the JWS protected header is not valid base64url
	// JSON.
	ErrInvalidHeader = errors.New("token header does not decode")
	// ErrUnsupportedAlgorithm means the JWS header alg is not AlgorithmRS256.
	ErrUnsupportedAlgorithm = errors.New("token is not signed with " + AlgorithmRS256)
	// ErrMissingKeyID means the JWS header carries an empty kid.
	ErrMissingKeyID = errors.New("token names no signing key")
	// ErrInvalidSignatureEncoding means the JWS signature segment does not
	// base64url-decode.
	ErrInvalidSignatureEncoding = errors.New("token signature does not decode")
	// ErrSignatureInvalid means the RS256 signature failed verification against
	// the public key.
	ErrSignatureInvalid = errors.New("token signature does not verify")
	// ErrInvalidPayload means the verified JWS payload could not be
	// base64url-decoded or unmarshaled into the caller's claims struct.
	ErrInvalidPayload = errors.New("token payload does not decode")
	// ErrTokenExpired means exp is missing, non-positive, or not after now
	// within the allowed clock skew.
	ErrTokenExpired = errors.New("token has expired")
	// ErrTokenNotYetValid means nbf is set and lies after now plus the allowed
	// clock skew.
	ErrTokenNotYetValid = errors.New("token is not yet valid")
)

type jwsHeader struct {
	Alg string `json:"alg"`
	Kid string `json:"kid"`
}

// Token is a compact RS256 JWS whose structure, algorithm, key id, and
// signature encoding have been validated and whose payload remains unread
// until VerifyClaims succeeds against the caller's RSA public key.
type Token struct {
	Kid          string
	signingInput string
	payload      string
	signature    []byte
}

// ParseRS256 validates a compact JWS's size, base64url structure, RS256
// algorithm pin, non-empty kid, and signature encoding without decoding the
// payload or consulting any key set.
func ParseRS256(raw string, maxBytes int) (Token, error) {
	if maxBytes <= 0 || len(raw) > maxBytes {
		return Token{}, ErrTokenTooLarge
	}
	segments := strings.Split(raw, jwsSeparator)
	if len(segments) != jwsSegments {
		return Token{}, ErrMalformedToken
	}
	for _, s := range segments {
		if !isBase64URLSegment(s) {
			return Token{}, ErrMalformedToken
		}
	}
	headerJSON, err := base64.RawURLEncoding.DecodeString(segments[0])
	if err != nil {
		return Token{}, ErrInvalidHeader
	}
	var header jwsHeader
	if err := json.Unmarshal(headerJSON, &header); err != nil {
		return Token{}, ErrInvalidHeader
	}
	// Pin the algorithm before any key is read so a token can never choose how
	// it is verified.
	if header.Alg != AlgorithmRS256 {
		return Token{}, ErrUnsupportedAlgorithm
	}
	if header.Kid == "" {
		return Token{}, ErrMissingKeyID
	}
	signature, err := base64.RawURLEncoding.DecodeString(segments[2])
	if err != nil {
		return Token{}, ErrInvalidSignatureEncoding
	}
	return Token{
		Kid:          header.Kid,
		signingInput: segments[0] + jwsSeparator + segments[1],
		payload:      segments[1],
		signature:    signature,
	}, nil
}

// isBase64URLSegment reports whether s is a non-empty unpadded base64url
// segment (RFC 7515 §7.1).
func isBase64URLSegment(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		b := s[i]
		if !((b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') || b == '-' || b == '_') {
			return false
		}
	}
	return true
}

// VerifyClaims verifies the RS256 signature against pub and, only after
// verification succeeds, base64url-decodes and JSON-unmarshals the payload
// into dst. It refuses nil or short RSA keys (< MinRSAModulusBits) as
// defense in depth.
func (t Token) VerifyClaims(pub *rsa.PublicKey, dst any) error {
	if pub == nil || pub.N == nil || pub.N.BitLen() < MinRSAModulusBits || pub.E < MinRSAExponent {
		return ErrSignatureInvalid
	}
	digest := sha256.Sum256([]byte(t.signingInput))
	if err := rsa.VerifyPKCS1v15(pub, crypto.SHA256, digest[:], t.signature); err != nil {
		return ErrSignatureInvalid
	}
	payload, err := base64.RawURLEncoding.DecodeString(t.payload)
	if err != nil {
		return ErrInvalidPayload
	}
	if err := json.Unmarshal(payload, dst); err != nil {
		return ErrInvalidPayload
	}
	return nil
}

// Audience decodes a JWT aud claim whether encoded as a single JSON string or
// as a JSON array of strings (RFC 7519 §4.1.3).
type Audience []string

// UnmarshalJSON decodes a string, an array of strings, or null into Audience.
func (a *Audience) UnmarshalJSON(b []byte) error {
	if bytes.Equal(bytes.TrimSpace(b), jsonNullBytes) {
		*a = nil
		return nil
	}
	var one string
	if err := json.Unmarshal(b, &one); err == nil {
		*a = Audience{one}
		return nil
	}
	var many []string
	if err := json.Unmarshal(b, &many); err != nil {
		return err
	}
	*a = Audience(many)
	return nil
}

// ContainsFold reports whether any audience entry equals target under Unicode
// case folding.
func (a Audience) ContainsFold(target string) bool {
	return slices.ContainsFunc(a, func(entry string) bool {
		return strings.EqualFold(entry, target)
	})
}

// CheckTimeClaims enforces exp and optional nbf against now with the given
// clock skew following RFC 7519 §4.1.4 and §4.1.5:
//   - exp must be positive and now must be strictly before exp + skew
//     (expired at now >= exp + skew);
//   - when nbf is non-zero, now must be at or after nbf - skew (and nbf past
//     maxClaimTimeSeconds is rejected so int64 overflow in time.Unix cannot
//     wrap a far-future nbf into the past).
func CheckTimeClaims(exp, nbf int64, now time.Time, skew time.Duration) error {
	if exp <= 0 || !time.Unix(exp, 0).Add(skew).After(now) {
		return ErrTokenExpired
	}
	if nbf != 0 && (nbf > maxClaimTimeSeconds || now.Before(time.Unix(nbf, 0).Add(-skew))) {
		return ErrTokenNotYetValid
	}
	return nil
}
