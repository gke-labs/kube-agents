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
	"bufio"
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	natsserver "github.com/nats-io/nats-server/v2/server"
	"github.com/nats-io/nkeys"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
)

// The rendered bus config has exactly one nkey user, in an account that holds
// nothing else, and the auth callout block does not exempt it. Read through
// the server's own parser, and then from a running server: with that user in
// its config, the server sends a nonce to a client before it authenticates,
// which is what a profile worker signs.
func TestTheRenderedConfigHasOneNkeyUserInAnAccountOfItsOwn(t *testing.T) {
	keys := a2aTestCalloutKeys(t)
	if !nkeys.IsValidPublicUserKey(keys.NonceUserPublic) {
		t.Fatalf("the generated nonce user key %q is not a public user key", keys.NonceUserPublic)
	}
	conf := string(buildA2ANATSConfigSecret(a2aTestAgent(), a2aTestCreds(), keys, nil).Data["nats.conf"])

	// The account as rendered: its one user, and no export, import or
	// JetStream line.
	account := "  NONCE {\n    users [\n      { nkey: " + keys.NonceUserPublic + " }\n    ]\n  }\n"
	if !strings.Contains(conf, account) {
		t.Errorf("the rendered config has no NONCE account of exactly this form:\n%s", account)
	}
	if n := strings.Count(conf, "{ nkey: "); n != 1 {
		t.Errorf("the rendered config has %d nkey users, want 1", n)
	}

	path := filepath.Join(t.TempDir(), "nats.conf")
	if err := os.WriteFile(path, []byte(a2aWithTestTLS(t, a2aSingleServerTestConf(t, conf))), 0o600); err != nil {
		t.Fatal(err)
	}
	opts, err := natsserver.ProcessConfigFile(path)
	if err != nil {
		t.Fatalf("the rendered nats.conf does not parse: %v", err)
	}
	if len(opts.Nkeys) != 1 {
		t.Fatalf("the server reads %d nkey users from the render, want 1", len(opts.Nkeys))
	}
	user := opts.Nkeys[0]
	if user.Nkey != keys.NonceUserPublic {
		t.Errorf("the nkey user is %q, want the stored public key %q", user.Nkey, keys.NonceUserPublic)
	}
	if user.Account == nil || user.Account.Name != "NONCE" {
		t.Errorf("the nkey user is in account %+v, want NONCE", user.Account)
	}
	for _, u := range opts.Users {
		if u.Account != nil && u.Account.Name == "NONCE" {
			t.Errorf("user %q is in the NONCE account; it holds the one nkey user and nothing else", u.Username)
		}
	}
	if opts.AuthCallout == nil {
		t.Fatal("the render has no auth callout block")
	}
	if opts.AuthCallout.Account == "NONCE" {
		t.Error("the auth callout runs in the NONCE account")
	}
	if slices.Contains(opts.AuthCallout.AuthUsers, keys.NonceUserPublic) {
		t.Error("auth_users names the nkey user; want the callout to decide a connection that names this key")
	}
	if len(opts.AuthCallout.AuthUsers) == 0 {
		t.Fatal("auth_users is empty; the check above would pass on no list at all")
	}
	// The render names no account in allowed_accounts, so the callout decides
	// the connections of each account.
	if len(opts.AuthCallout.AllowedAccounts) != 0 {
		t.Errorf("allowed_accounts names %v, want none: the callout decides the connections of each account", opts.AuthCallout.AllowedAccounts)
	}

	// A running server: the INFO line it sends first carries a nonce.
	s, _ := a2aStartRenderedServer(t, conf)
	conn, err := net.DialTimeout("tcp", s.Addr().String(), 5*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	if err := conn.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadString('\n')
	if err != nil {
		t.Fatalf("reading the server's INFO line: %v", err)
	}
	body, ok := strings.CutPrefix(line, "INFO ")
	if !ok {
		t.Fatalf("the server's first line is not INFO: %q", line)
	}
	var info struct {
		Nonce string `json:"nonce"`
	}
	if err := json.Unmarshal([]byte(body), &info); err != nil {
		t.Fatalf("the server's INFO line does not parse: %v", err)
	}
	if info.Nonce == "" {
		t.Error("the server sends no nonce in its INFO line, so a profile worker has nothing to sign with its pod's key")
	}
}

// The nonce user's public key is made once, stored, and read back on each
// later pass: two renders of the same install carry the same key, so the
// server config does not change under the clients. The Secret holds no seed
// for it.
func TestTheNonceUserKeyIsMadeOnceAndReadBack(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	// A real UID, so the owner check compares two UIDs that are set.
	agent.UID = "platform-agent-uid"
	r, cl := mcpTestReconciler(t)

	first, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if !nkeys.IsValidPublicUserKey(first.NonceUserPublic) {
		t.Fatalf("the first pass made the nonce user key %q, which is not a public user key", first.NonceUserPublic)
	}
	second, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if second.NonceUserPublic != first.NonceUserPublic {
		t.Errorf("the second pass has the nonce user key %q and the first %q: the stored key was made again, not read back", second.NonceUserPublic, first.NonceUserPublic)
	}
	render := func(keys *a2aCalloutKeys) string {
		return string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), keys, nil).Data["nats.conf"])
	}
	if render(first) != render(second) {
		t.Error("two renders of the same install differ, so each pass would change the server config")
	}
	if !strings.Contains(render(second), "{ nkey: "+first.NonceUserPublic+" }") {
		t.Error("the render does not carry the stored nonce user key")
	}

	stored := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: a2aCalloutKeysName(agent), Namespace: agent.Namespace}, stored); err != nil {
		t.Fatal(err)
	}
	if got := string(stored.Data["nonce-user-public"]); got != first.NonceUserPublic {
		t.Errorf("the Secret stores %q under nonce-user-public, want the key the pass returned, %q", got, first.NonceUserPublic)
	}
	// Only the public key: no value of the Secret is a user seed.
	for key, value := range stored.Data {
		if prefix, _, err := nkeys.DecodeSeed(value); err == nil && prefix == nkeys.PrefixByteUser {
			t.Errorf("the Secret stores a user seed under %q; the nonce user's seed is dropped when the key is made", key)
		}
	}
}

// A Secret from before the key existed holds two whole keypairs. The pass
// adds the nonce user's key and leaves the keypairs as they are: a new issuer
// would be a restart of the bus.
func TestAnOlderCalloutKeysSecretGetsTheNonceUserKeyAndKeepsItsKeypairs(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	// A real UID, so the owner check compares two UIDs that are set.
	agent.UID = "platform-agent-uid"
	before, data, err := generateA2ACalloutKeys()
	if err != nil {
		t.Fatal(err)
	}
	delete(data, a2aCalloutNonceUserPubKey)
	older := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutKeysName(agent), Namespace: agent.Namespace}, Data: data}
	if err := ctrl.SetControllerReference(agent, older, setupScheme()); err != nil {
		t.Fatal(err)
	}
	r, cl := mcpTestReconciler(t, older)

	first, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if !nkeys.IsValidPublicUserKey(first.NonceUserPublic) {
		t.Fatalf("the pass added the nonce user key %q, which is not a public user key", first.NonceUserPublic)
	}
	if first.IssuerPublic != before.IssuerPublic || first.XKeyPublic != before.XKeyPublic {
		t.Error("the pass that added the nonce user key changed the callout's keypairs")
	}
	stored := &corev1.Secret{}
	if err := cl.Get(ctx, types.NamespacedName{Name: older.Name, Namespace: older.Namespace}, stored); err != nil {
		t.Fatal(err)
	}
	if string(stored.Data[a2aCalloutIssuerSeedKey]) != before.IssuerSeed || string(stored.Data[a2aCalloutXKeySeedKey]) != before.XKeySeed {
		t.Error("the pass that added the nonce user key rewrote a stored seed")
	}
	second, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
	if err != nil {
		t.Fatal(err)
	}
	if second.NonceUserPublic != first.NonceUserPublic {
		t.Errorf("the key added on one pass (%q) was made again on the next (%q)", first.NonceUserPublic, second.NonceUserPublic)
	}
}

// Only a stored value that is exactly one public user key is read back. Each
// other stored value counts as missing: the pass stores a new key in its
// place, and the render has the new key alone.
func TestAStoredNonceUserValueThatIsNotAPublicUserKeyReachesNoRender(t *testing.T) {
	ctx := context.Background()
	agent := a2aTestAgent()
	// A real UID, so the owner check compares two UIDs that are set.
	agent.UID = "platform-agent-uid"
	good, err := generateA2ANonceUserPublic()
	if err != nil {
		t.Fatal(err)
	}
	userKP, _ := nkeys.CreateUser()
	userSeed, _ := userKP.Seed()
	accountKP, _ := nkeys.CreateAccount()
	accountPub, _ := accountKP.PublicKey()

	for name, value := range map[string]string{
		"a key with more text after it":    good + "\n  # addedbythetest\n      { nkey: " + good,
		"a key with a newline inside it":   good[:20] + "\n" + good[20:],
		"a key with a line after it":       good + "\n",
		"a user seed":                      string(userSeed),
		"a public key of another key type": accountPub,
		"an empty value":                   "",
		"text that is not a key":           "not-a-key",
	} {
		t.Run(name, func(t *testing.T) {
			before, data, err := generateA2ACalloutKeys()
			if err != nil {
				t.Fatal(err)
			}
			data[a2aCalloutNonceUserPubKey] = []byte(value)
			stored := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: a2aCalloutKeysName(agent), Namespace: agent.Namespace}, Data: data}
			if got := readA2ANonceUserPublic(stored); got != "" {
				t.Fatalf("the stored value %q was read back as the nonce user key %q", value, got)
			}
			if err := ctrl.SetControllerReference(agent, stored, setupScheme()); err != nil {
				t.Fatal(err)
			}
			r, _ := mcpTestReconciler(t, stored)
			keys, err := r.ensureA2ACalloutKeysSecret(ctx, agent)
			if err != nil {
				t.Fatal(err)
			}
			if keys.NonceUserPublic == value || !nkeys.IsValidPublicUserKey(keys.NonceUserPublic) || strings.ContainsAny(keys.NonceUserPublic, " \n\"") {
				t.Errorf("the pass returned %q for the stored value %q, want a new public user key", keys.NonceUserPublic, value)
			}
			if keys.IssuerPublic != before.IssuerPublic || keys.XKeyPublic != before.XKeyPublic {
				t.Error("the pass that replaced the nonce user key changed the callout's keypairs")
			}
			conf := string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), keys, nil).Data["nats.conf"])
			if strings.Contains(conf, "addedbythetest") || strings.Count(conf, "{ nkey: ") != 1 {
				t.Errorf("the stored value reached nats.conf:\n%s", conf)
			}
		})
	}
}
