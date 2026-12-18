// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"os"
	"sync"
	"time"
)

const (
	caCommonName         = "kube-agents-mock-fleet-ca"
	caOrganization       = "kube-agents-mock-fleet"
	caValidityDuration   = 7 * 24 * time.Hour
	leafValidityDuration = 24 * time.Hour
	leafRenewMargin      = 1 * time.Hour
	maxLeafCacheEntries  = 4096
	certBackdateMargin   = 5 * time.Minute
	serialBitLength      = 128
	caCertFileMode       = 0o600
	pemBlockCert         = "CERTIFICATE"
	pemBlockECKey        = "EC PRIVATE KEY"
)

type cachedLeaf struct {
	cert     *tls.Certificate
	notAfter time.Time
}

// EphemeralCA mints on-the-fly TLS leaf certificates for intercepted hostnames
// so any pod trusting spec.proxy.caBundleRef accepts mock GCP, GitHub, and
// virtual cluster endpoints without skipping TLS verification.
type EphemeralCA struct {
	cert    *x509.Certificate
	signer  *ecdsa.PrivateKey
	certPEM []byte

	mu    sync.RWMutex
	cache map[string]cachedLeaf
}

func newEphemeralCA() (*EphemeralCA, error) {
	signer, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, fmt.Errorf("generate CA signer: %w", err)
	}
	serial, err := randomSerial()
	if err != nil {
		return nil, err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject: pkix.Name{
			CommonName:   caCommonName,
			Organization: []string{caOrganization},
		},
		NotBefore:             now.Add(-certBackdateMargin),
		NotAfter:              now.Add(caValidityDuration),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &signer.PublicKey, signer)
	if err != nil {
		return nil, fmt.Errorf("create CA certificate: %w", err)
	}
	parsed, err := x509.ParseCertificate(der)
	if err != nil {
		return nil, fmt.Errorf("parse CA certificate: %w", err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: pemBlockCert, Bytes: der})
	return &EphemeralCA{
		cert:    parsed,
		signer:  signer,
		certPEM: certPEM,
		cache:   make(map[string]cachedLeaf),
	}, nil
}

func (c *EphemeralCA) CertPEM() []byte { return c.certPEM }

func (c *EphemeralCA) CertBase64() string {
	return base64.StdEncoding.EncodeToString(c.certPEM)
}

func (c *EphemeralCA) WriteCertFile(path string) error {
	if path == "" {
		return nil
	}
	return os.WriteFile(path, c.certPEM, caCertFileMode)
}

// leafUsable reports whether a cached leaf serves another handshake. A leaf
// is renewed leafRenewMargin before it expires, except a leaf that already
// lasts as long as the CA: a new one could last no longer, so it is used
// until it expires.
func (c *EphemeralCA) leafUsable(leaf cachedLeaf, now time.Time) bool {
	if now.Add(leafRenewMargin).Before(leaf.notAfter) {
		return true
	}
	return !leaf.notAfter.Before(c.cert.NotAfter) && now.Before(leaf.notAfter)
}

func (c *EphemeralCA) LeafCert(host string) (*tls.Certificate, error) {
	if stripped, _, err := net.SplitHostPort(host); err == nil {
		host = stripped
	}
	now := time.Now()
	if !now.Before(c.cert.NotAfter) {
		return nil, fmt.Errorf("ephemeral CA expired at %s", c.cert.NotAfter.Format(time.RFC3339))
	}
	c.mu.RLock()
	if existing, ok := c.cache[host]; ok && c.leafUsable(existing, now) {
		c.mu.RUnlock()
		return existing.cert, nil
	}
	c.mu.RUnlock()

	c.mu.Lock()
	defer c.mu.Unlock()
	now = time.Now()
	if !now.Before(c.cert.NotAfter) {
		return nil, fmt.Errorf("ephemeral CA expired at %s", c.cert.NotAfter.Format(time.RFC3339))
	}
	if existing, ok := c.cache[host]; ok && c.leafUsable(existing, now) {
		return existing.cert, nil
	}
	leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, fmt.Errorf("generate leaf signer for %s: %w", host, err)
	}
	serial, err := randomSerial()
	if err != nil {
		return nil, err
	}
	notAfter := now.Add(leafValidityDuration)
	if notAfter.After(c.cert.NotAfter) {
		notAfter = c.cert.NotAfter
	}
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: host},
		NotBefore:    now.Add(-certBackdateMargin),
		NotAfter:     notAfter,
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	if ip := net.ParseIP(host); ip != nil {
		tmpl.IPAddresses = []net.IP{ip}
	} else {
		tmpl.DNSNames = []string{host}
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, c.cert, &leafKey.PublicKey, c.signer)
	if err != nil {
		return nil, fmt.Errorf("sign leaf cert for %s: %w", host, err)
	}
	keyDER, err := x509.MarshalECPrivateKey(leafKey)
	if err != nil {
		return nil, fmt.Errorf("marshal leaf signer: %w", err)
	}
	tlsCert, err := tls.X509KeyPair(
		pem.EncodeToMemory(&pem.Block{Type: pemBlockCert, Bytes: der}),
		pem.EncodeToMemory(&pem.Block{Type: pemBlockECKey, Bytes: keyDER}),
	)
	if err != nil {
		return nil, fmt.Errorf("load leaf key pair: %w", err)
	}
	if len(c.cache) >= maxLeafCacheEntries {
		clear(c.cache)
	}
	c.cache[host] = cachedLeaf{cert: &tlsCert, notAfter: notAfter}
	return &tlsCert, nil
}

func randomSerial() (*big.Int, error) {
	limit := new(big.Int).Lsh(big.NewInt(1), serialBitLength)
	return rand.Int(rand.Reader, limit)
}
