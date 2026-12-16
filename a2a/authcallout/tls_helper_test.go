package authcallout

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// renderedTLSDir is the directory the operator's rendered nats.conf names for
// the serving pair: the NATS pod's mount of the serving Secret.
const renderedTLSDir = "/etc/nats-tls/"

// testDialTimeout is the suite's connect budget, on both ends. A connect
// here is a TLS handshake plus the server's round trip to the callout, and
// the shipped shape bounds it at two seconds four times over: the client
// library's default dial timeout, and on the server the TLS handshake
// deadline, the authorization timeout the callout answers within, and the
// first ping to a client, which the Go client reads as a failed connect
// before it is authenticated (docs/designs/spec-nats-deployment.md,
// "authorization.timeout"). Under the race detector on a loaded runner the
// suite's own connects crossed two seconds, and the i/o timeout read as a
// refusal in whichever test happened to be connecting. None of the four is
// what this suite asserts, so the harness's dial option carries this on the
// client side and startHarness/startLiveHarness set it on the embedded
// server (serverConnectBudget); the rendered conf is untouched. The callout
// holds a fifth bound, authDecisionBudget, measured from the request's
// receipt and so spent queueing behind its worker slots: a burst of
// connections whose handshakes a loaded runner spreads past it is refused,
// as "authorization timed out" while it waits for a slot or as a rejected
// token when the bound ends a review under way. serveCallout lifts that one
// too, and the token review's own bound with it. Three
// clients stay at their own budgets: lib.Connect's callers keep its 10 s
// dial timeout; the worker adapter the session tests run opens a second,
// raw connection in dialBus with the library's 2 s; and the nats CLI
// (natscli_test.go) has no connect-timeout flag, so its connects keep the
// library's 2 s too. For those three only the server side widens.
const testDialTimeout = 30 * time.Second

// sharedTLSDir holds the CA and serving pair every harness in this package
// serves with. TestMain mints it once and points NATS_CA_FILE at its CA, so
// no test sets the environment to start a harness and the tests can run in
// parallel.
var sharedTLSDir string

// TestMain mints the package's CA and serving pair and exports the CA the
// way a pod the operator rendered has it, before any test starts.
func TestMain(m *testing.M) {
	os.Exit(runWithSharedTLS(m))
}

func runWithSharedTLS(m *testing.M) int {
	dir, err := os.MkdirTemp("", "authcallout-tls-")
	if err != nil {
		fmt.Fprintln(os.Stderr, "minting the test bus CA:", err)
		return 1
	}
	defer os.RemoveAll(dir)
	if err := mintTestTLS(dir); err != nil {
		fmt.Fprintln(os.Stderr, "minting the test bus CA:", err)
		return 1
	}
	// The production clients this suite drives through lib (the worker
	// adapter, the agent principal) read their trust from the environment,
	// as they do in a pod the operator rendered.
	if err := os.Setenv(lib.EnvNATSCAFile, filepath.Join(dir, "ca.crt")); err != nil {
		fmt.Fprintln(os.Stderr, "exporting the test bus CA:", err)
		return 1
	}
	sharedTLSDir = dir
	return m.Run()
}

// withTestTLS points the rendered conf's tls block at the package's CA and
// serving pair (sharedTLSDir), and returns the conf with the client option
// that trusts that CA and sets the suite's connect timeout
// (testDialTimeout). It is the third mechanical substitution beside the
// callout's public keys: the render requires TLS of every client, and a
// test process has no /etc/nats-tls.
func withTestTLS(t *testing.T, conf string) (string, nats.Option) {
	t.Helper()
	if !strings.Contains(conf, renderedTLSDir) {
		t.Fatalf("the rendered nats.conf no longer names %s; the TLS substitution would be inert", renderedTLSDir)
	}
	rootCAs, timeout := nats.RootCAs(filepath.Join(sharedTLSDir, "ca.crt")), nats.Timeout(testDialTimeout)
	dial := func(o *nats.Options) error {
		if err := rootCAs(o); err != nil {
			return err
		}
		return timeout(o)
	}
	return strings.ReplaceAll(conf, renderedTLSDir, sharedTLSDir+"/"), dial
}

// anotherTestCA mints a second CA, one no harness serves under, and returns
// its certificate file.
func anotherTestCA(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if err := mintTestTLS(dir); err != nil {
		t.Fatal(err)
	}
	return filepath.Join(dir, "ca.crt")
}

// mintTestTLS writes a new CA (ca.crt) and a serving pair it signed for
// localhost and 127.0.0.1 (tls.crt, tls.key) into dir.
func mintTestTLS(dir string) error {
	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	now := time.Now()
	caTmpl := &x509.Certificate{
		SerialNumber:          big.NewInt(1),
		Subject:               pkix.Name{CommonName: "test bus CA"},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.Add(time.Hour),
		KeyUsage:              x509.KeyUsageCertSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		return err
	}
	caCert, err := x509.ParseCertificate(caDER)
	if err != nil {
		return err
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	tmpl := &x509.Certificate{
		SerialNumber: big.NewInt(2),
		Subject:      pkix.Name{CommonName: "localhost"},
		DNSNames:     []string{"localhost"},
		IPAddresses:  []net.IP{net.ParseIP("127.0.0.1")},
		NotBefore:    now.Add(-time.Hour),
		NotAfter:     now.Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, caCert, &key.PublicKey, caKey)
	if err != nil {
		return err
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return err
	}
	for _, f := range []struct {
		name, typ string
		der       []byte
	}{{"ca.crt", "CERTIFICATE", caDER}, {"tls.crt", "CERTIFICATE", der}, {"tls.key", "PRIVATE KEY", keyDER}} {
		if err := os.WriteFile(filepath.Join(dir, f.name), pem.EncodeToMemory(&pem.Block{Type: f.typ, Bytes: f.der}), 0o600); err != nil {
			return err
		}
	}
	return nil
}

// serverConnectBudget lifts the embedded server's three two-second ceilings
// on an unauthenticated connection to the suite's connect budget; see
// testDialTimeout. Set on the parsed options, so the rendered conf the
// tests load keeps the shipped values.
func serverConnectBudget(opts *natsserver.Options) {
	opts.TLSTimeout = testDialTimeout.Seconds()
	opts.AuthTimeout = testDialTimeout.Seconds()
	opts.DisableShortFirstPing = true
}

// serveCallout subscribes the callout on conn and returns once the server
// holds the subscription, with the callout's decision and review budgets
// lifted to the suite's connect budget; see testDialTimeout.
//
// The flush is the harness's, not Subscribe's (which says why it has none).
// A SUB is written by the client's flusher goroutine some time after
// Subscribe returns, and the server waits out its whole authorization
// timeout on a request it published to no subscriber. A test that dials
// straight after the harness returns could get there first, and its connect
// then failed as an i/o timeout at testDialTimeout. The server answers the
// flush's PING after it has processed the SUB before it.
func serveCallout(t *testing.T, svc *Service, validator *TokenValidator, conn *nats.Conn) {
	t.Helper()
	svc.decisionBudget = testDialTimeout
	validator.reviewBudget = testDialTimeout
	if _, err := svc.Subscribe(conn); err != nil {
		t.Fatalf("Subscribe: %v", err)
	}
	if err := conn.FlushTimeout(testDialTimeout); err != nil {
		t.Fatalf("the server did not acknowledge the callout's subscription: %v", err)
	}
}
