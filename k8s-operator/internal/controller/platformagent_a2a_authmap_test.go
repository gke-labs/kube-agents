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
	"encoding/json"
	"flag"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// calloutFixturePath is the rendered map the a2a module's callout parses in its
// own test. The two modules cannot import each other, so this file is the
// contract between them: the operator writes it, the callout reads it, and a
// field renamed on one side fails on the other.
//
// Regenerate with: go test ./internal/controller/ -run TestRenderedAuthMap -update
const calloutFixturePath = "../../../a2a/authcallout/testdata/rendered-identity-map.json"

var updateAuthMapFixture = flag.Bool("update", false, "rewrite the callout's identity-map fixture from the current render")

func authMapTestAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "agent", Namespace: "kubeagents-system"},
	}
}

// singleA2AAuthMapShard renders the map and returns its one shard and the
// version. The maps these tests render fit in one shard by a wide margin, and
// a test that reads shard 0 of several would be reading part of the map, so a
// render that cuts more than one is a failure here, not a thing to pick from.
func singleA2AAuthMapShard(t *testing.T, agent *agentv1alpha1.PlatformAgent, profiles []agentv1alpha1.AgentProfile) (*corev1.ConfigMap, string) {
	t.Helper()
	cms, version, err := buildA2AAuthMapConfigMaps(agent, profiles, nil)
	if err != nil {
		t.Fatalf("buildA2AAuthMapConfigMaps: %v", err)
	}
	if len(cms) != 1 {
		t.Fatalf("the map rendered as %d shards; this test reads one", len(cms))
	}
	return cms[0], version
}

func TestRenderedAuthMapCarriesEveryCalloutPrincipalAndNoStaticOne(t *testing.T) {
	agent := authMapTestAgent()
	cm, version := singleA2AAuthMapShard(t, agent, nil)

	var doc a2aAuthMapDocument
	if err := json.Unmarshal([]byte(cm.Data[a2aAuthMapKey]), &doc); err != nil {
		t.Fatalf("rendered map does not parse: %v", err)
	}

	got := map[string]bool{}
	for _, id := range doc.Identities {
		got[id.User] = true
	}
	for _, id := range calloutIdentities(agent) {
		if !got[id.user] {
			t.Errorf("callout principal %q is missing from the map; it would be refused at connect", id.user)
		}
	}
	// A static principal in the map would be served by BOTH the callout and
	// the config's auth_users exemption, and which one answered would depend
	// on how the client happened to connect.
	//
	// The gateway is the one exception, for the window between its token
	// entry landing and its static user going (#5301): the two are keyed
	// apart, by password and by ServiceAccount token, and the gateway's
	// A2A_GATEWAY_BUS_AUTH picks which it presents (gatewayCalloutEntry).
	for _, id := range staticIdentities(agent) {
		if got[id.user] && id.user != a2aGatewayUser {
			t.Errorf("static principal %q is in the callout map; it is authenticated by nats.conf and must not be in both", id.user)
		}
	}
	if !got[a2aGatewayUser] {
		t.Errorf("the gateway's token entry is missing from the map; a gateway on A2A_GATEWAY_BUS_AUTH=token would be refused at connect")
	}

	if doc.Version != version {
		t.Errorf("version in the document (%q) differs from the one returned (%q)", doc.Version, version)
	}
	if cm.Annotations[a2aAuthMapVersionAnnotation] != version {
		t.Errorf("version annotation = %q, want %q", cm.Annotations[a2aAuthMapVersionAnnotation], version)
	}
	// A map that fits is shard 0 of 1, stamped as such inside and out, under
	// the numbered name: the callout watches no other.
	if doc.Shard != 0 || doc.Shards != 1 {
		t.Errorf("a one-shard map is stamped shard %d of %d, want 0 of 1", doc.Shard, doc.Shards)
	}
	if cm.Name != agent.Name+"-a2a-authmap-0" {
		t.Errorf("the one shard is named %q, want %q", cm.Name, agent.Name+"-a2a-authmap-0")
	}
	if cm.Annotations[a2aAuthMapShardAnnotation] != "0" || cm.Annotations[a2aAuthMapShardsAnnotation] != "1" {
		t.Errorf("shard annotations = %q of %q, want 0 of 1", cm.Annotations[a2aAuthMapShardAnnotation], cm.Annotations[a2aAuthMapShardsAnnotation])
	}
}

// The version has to be a function of the grants and nothing else: stable
// across renders of an unchanged deployment, and different the moment a grant
// moves. A version that churns makes BusCredentialsReady flap; one that does
// not move on a real change makes it lie.
func TestTheMapVersionNamesTheContent(t *testing.T) {
	first, err := renderA2AAuthMap(authMapTestAgent(), nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap: %v", err)
	}
	second, err := renderA2AAuthMap(authMapTestAgent(), nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap: %v", err)
	}
	if first.Version != second.Version {
		t.Errorf("two renders of one deployment gave versions %q and %q", first.Version, second.Version)
	}

	// A different namespace means different ServiceAccount names, which is
	// a real change to who the map authenticates.
	other := authMapTestAgent()
	other.Namespace = "somewhere-else"
	moved, err := renderA2AAuthMap(other, nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap: %v", err)
	}
	if moved.Version == first.Version {
		t.Error("moving every ServiceAccount to another namespace did not change the version")
	}
}

// The map keys on whatever ServiceAccount the workload actually runs as. Two
// renders of the same name, from two functions, in two files: the map's key and
// the Job's ServiceAccountName. If they drift, the Job authenticates with a
// valid token and the callout answers that it knows nobody by that name — the
// failure that looks like the callout is broken when it is doing exactly what
// it was told.
//
// Asserted against the rendered Job object rather than against the helper both
// sides call, because calling the helper twice would agree with itself no
// matter what either render does.
func TestTheMapKeysOnTheServiceAccountTheProvisionJobRunsAs(t *testing.T) {
	agent := authMapTestAgent()

	job := buildA2AProvisionJob(agent)
	sa := job.Spec.Template.Spec.ServiceAccountName
	if sa == "" {
		t.Fatal("the provision Job renders no ServiceAccountName; the check below would pass on the empty string")
	}
	want := "system:serviceaccount:" + agent.Namespace + ":" + sa

	doc, err := renderA2AAuthMap(agent, nil)
	if err != nil {
		t.Fatalf("renderA2AAuthMap: %v", err)
	}
	for _, id := range doc.Identities {
		if id.User == "provision" {
			if id.ServiceAccount != want {
				t.Errorf("provision principal keys on %q, but the Job runs as %q", id.ServiceAccount, want)
			}
			return
		}
	}
	t.Fatal("no provision principal in the rendered map")
}

// The wildcard readability check, asserted because the default JSON encoder
// silently undoes it. Every subject list here is full of > wildcards and the
// escaped form is what an operator would be reading at 3 AM.
func TestTheRenderedMapIsReadable(t *testing.T) {
	cm, _ := singleA2AAuthMapShard(t, authMapTestAgent(), nil)
	body := cm.Data[a2aAuthMapKey]

	// The escape Go's default encoder would emit for the NATS wildcard,
	// spelled as its six literal characters rather than written out, so that
	// nothing between here and the file can quietly turn it back into the
	// character it is standing in for.
	escapedWildcard := `\u` + `003e`
	if strings.Contains(body, escapedWildcard) {
		t.Errorf("rendered map contains %s escapes; SetEscapeHTML(false) was lost", escapedWildcard)
	}
	if !strings.Contains(body, "_INBOX.provision.>") {
		t.Error("rendered map does not carry the provision inbox grant as a plain wildcard")
	}
}

// The cross-module contract. The a2a module's callout parses this exact file in
// its own test suite, with unknown fields refused, so a field renamed here
// without being renamed there fails on the other side of the repo.
func TestRenderedAuthMapMatchesTheCalloutFixture(t *testing.T) {
	cm, _ := singleA2AAuthMapShard(t, authMapTestAgent(), nil)
	rendered := cm.Data[a2aAuthMapKey]

	path := filepath.Clean(calloutFixturePath)
	if *updateAuthMapFixture {
		if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
			t.Fatalf("creating fixture directory: %v", err)
		}
		if err := os.WriteFile(path, []byte(rendered), 0o644); err != nil {
			t.Fatalf("writing fixture: %v", err)
		}
		t.Logf("wrote %s", path)
		return
	}

	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the callout fixture: %v\nRegenerate with: go test ./internal/controller/ -run TestRenderedAuthMap -update", err)
	}
	if string(want) != rendered {
		t.Errorf("the rendered map and the fixture the callout parses have diverged.\nRegenerate with: go test ./internal/controller/ -run TestRenderedAuthMap -update\n--- fixture\n%s\n--- rendered\n%s", want, rendered)
	}
}

// natsConfFixturePath is the operator's real rendered nats.conf, which the a2a
// module's integration test starts an actual nats-server from.
//
// This is the other half of the same contract as the identity-map fixture, and
// it closes the larger gap: a callout test written against a hand-written
// config proves the callout works against THAT config, not against the one this
// operator ships. With the real render in the loop, a malformed auth_callout
// block, a missing max_control_line, or a static user left out of auth_users
// fails over in the a2a suite instead of on a cluster.
//
// Only public halves are written. The seeds stay out of the repository, and the
// consuming test substitutes its own keypair's public values so it can hold the
// matching seeds.
//
// Regenerate with: go test ./internal/controller/ -run TestRenderedNATSConf -update
const natsConfFixturePath = "../../../a2a/authcallout/testdata/rendered-nats.conf"

func TestRenderedNATSConfMatchesTheCalloutFixture(t *testing.T) {
	// A single-server render: the callout suite starts one server from this
	// file, and a cluster block would have it wait for peers that do not
	// exist. TestTheRenderedClusterFormsOverVerifiedRoutes runs the cluster.
	agent := authMapTestAgent()
	if agent.Spec.Harness == nil {
		agent.Spec.Harness = &agentv1alpha1.HarnessSpec{}
	}
	if agent.Spec.Harness.Tuning == nil {
		agent.Spec.Harness.Tuning = &agentv1alpha1.TuningSpec{}
	}
	agent.Spec.Harness.Tuning.BusReplicas = ptr.To(1)
	conf := string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), a2aTestCalloutKeys(t), nil).Data["nats.conf"])

	// The two values the pod supplies and a test process cannot: the server
	// name, from the pod's env, and a pid file on the pod's data volume.
	conf = strings.Replace(conf, "server_name: $POD_NAME", "server_name: a2a-nats-0", 1)
	conf = strings.Replace(conf, `pid_file: "`+a2aNATSPIDFile+`"`, `pid_file: ""`, 1)

	// The generated keys differ on every run, so the committed fixture is
	// normalised to a stable placeholder. The consuming test replaces these
	// with real values anyway; what has to stay byte-stable here is the
	// structure around them.
	conf = a2aNormaliseKeyLine(conf, "issuer: ", "A")
	conf = a2aNormaliseKeyLine(conf, "xkey: ", "X")

	path := filepath.Clean(natsConfFixturePath)
	if *updateAuthMapFixture {
		if err := os.WriteFile(path, []byte(conf), 0o644); err != nil {
			t.Fatalf("writing fixture: %v", err)
		}
		t.Logf("wrote %s", path)
		return
	}

	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("reading the nats.conf fixture: %v\nRegenerate with: go test ./internal/controller/ -run TestRenderedNATSConf -update", err)
	}
	if string(want) != conf {
		t.Errorf("the rendered nats.conf and the fixture the callout suite starts a server from have diverged.\nRegenerate with: go test ./internal/controller/ -run TestRenderedNATSConf -update")
	}
}

// a2aNormaliseKeyLine replaces a generated public key with a stable
// placeholder of the same prefix, so the fixture diffs on structure rather than
// on entropy.
func a2aNormaliseKeyLine(conf, prefix, keyPrefix string) string {
	i := strings.Index(conf, prefix+keyPrefix)
	if i < 0 {
		return conf
	}
	start := i + len(prefix)
	end := start
	for end < len(conf) && conf[end] != '\n' {
		end++
	}
	return conf[:start] + keyPrefix + "PLACEHOLDERPUBLICKEYSUBSTITUTEDBYTHECALLOUTTESTSUITE" + conf[end:]
}

// The render is the operator's last chance to notice it is about to publish a
// map the callout will throw away.
//
// The failure this closes is not a refused connection — it is a condition that
// lies. The callout keeps serving the previous map when a new one fails to
// parse, so its readiness probe stays green, so the Deployment stays Ready, so
// setBusCredentialsReady sets True and names the version this reconcile
// rendered. The operator reports it is serving a map that was rejected, and
// goes on reporting it until someone reads the callout's own /status.
func TestTheRenderedMapSatisfiesTheCalloutsOwnRules(t *testing.T) {
	doc, err := renderA2AAuthMap(authMapTestAgent(), nil)
	if err != nil {
		t.Fatalf("the map this operator renders today does not satisfy the callout's rules: %v", err)
	}
	if len(doc.Identities) == 0 {
		t.Fatal("the render produced no identities, so the check below proves nothing")
	}
}

// One case per rule, each written as the edit a maintainer would plausibly
// make. The narrowed-entry case is the one that motivated the check: adding a
// publish grant to the session principal looks like every other grant edit in
// the file, and is the one edit that turns per-session narrowing back into a
// shared credential.
func TestTheRenderTimeMapCheckRefusesWhatTheCalloutWouldRefuse(t *testing.T) {
	ok := func() []a2aAuthMapIdentity {
		return []a2aAuthMapIdentity{
			{
				ServiceAccount: "system:serviceaccount:kubeagents-system:agent-a2a-gateway",
				User:           "gateway",
				Account:        a2aAccountControl,
				Grants: a2aAuthMapGrants{
					Publish:   []string{"a2a.tasks.>"},
					Subscribe: []string{"_INBOX.gateway.>"},
				},
			},
			{
				ServiceAccount: "system:serviceaccount:kubeagents-system:agent-a2a-session",
				User:           "session",
				Account:        a2aAccountApp,
				Narrowing:      a2aNarrowingPod,
			},
		}
	}

	if err := validateA2AAuthMapIdentities(ok()); err != nil {
		t.Fatalf("the baseline map was refused, so every case below is untrustworthy: %v", err)
	}

	cases := map[string]func([]a2aAuthMapIdentity) []a2aAuthMapIdentity{
		"a narrowed entry that also carries grants": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].Grants.Publish = []string{"a2a.tasks.>"}
			return ids
		},
		"a narrowed entry carrying only a subscribe": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].Grants.Subscribe = []string{"a2a.tasks.>"}
			return ids
		},
		"a narrowed entry in the control account": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].Account = a2aAccountControl
			return ids
		},
		"a narrowed entry in the console account": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			for i := range ids {
				if ids[i].Narrowing == a2aNarrowingPod {
					ids[i].Account = a2aAccountConsole
				}
			}
			return ids
		},
		"a narrowing the callout does not implement": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].Narrowing = "namespace"
			return ids
		},
		"an entry with neither grants nor narrowing": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Grants = a2aAuthMapGrants{}
			return ids
		},
		// The half-empty shapes, which are the ones that look like a
		// working entry. An empty allow list is minted as unrestricted on
		// that side, so dropping either half of a render widens the
		// principal rather than narrowing it.
		"an entry whose publish grants were dropped": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Grants.Publish = nil
			return ids
		},
		"an entry whose subscribe grants were dropped": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Grants.Subscribe = nil
			return ids
		},
		"an entry in the system account": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Account = a2aAccountSys
			return ids
		},
		"a username that is not a ServiceAccount": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].ServiceAccount = "kubernetes-admin"
			return ids
		},
		"two entries for one ServiceAccount": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].ServiceAccount = ids[0].ServiceAccount
			return ids
		},
		"two entries sharing a NATS user": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[1].User = ids[0].User
			return ids
		},
		"no identities at all": func([]a2aAuthMapIdentity) []a2aAuthMapIdentity {
			return nil
		},
		// Only the dispatcher's entry reads held profiles (#5935).
		"held profiles on an entry that isn't the dispatcher's": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Held = []string{"newcomer"}
			return ids
		},
		"a held name that is not a subject token": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			return append(ids, a2aTestBucketedDispatcherEntry("a.b"))
		},
		"a held name twice": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			return append(ids, a2aTestBucketedDispatcherEntry("a", "a"))
		},
		// The callout refuses a padded audience; so must the operator, or the
		// callout keeps serving its previous map while this one reads Ready.
		"a padded audience": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Narrowing, ids[0].Audience = "", " a2a-bus-broker-taskends "
			return ids
		},
		"an audience that is only spaces": func(ids []a2aAuthMapIdentity) []a2aAuthMapIdentity {
			ids[0].Narrowing, ids[0].Audience = "", "   "
			return ids
		},
	}

	for name, mutate := range cases {
		t.Run(name, func(t *testing.T) {
			if err := validateA2AAuthMapIdentities(mutate(ok())); err == nil {
				t.Error("the render accepted a map the callout refuses, so BusCredentialsReady would report a version that was never served")
			}
		})
	}
}

// a2aIdentityMapSchemaKeys is the JSON shape each schema version promises: every
// key the renderer may emit anywhere in the document, sorted.
//
// The callout parses with DisallowUnknownFields, so a key added here that a
// running callout does not know is a map it refuses -- while keeping its
// readiness probe green and its previous map in service. The pod template
// carries a2aIdentityMapSchema so that addition rolls the callout; this table
// is what makes the constant load-bearing rather than decorative, since a field
// added without a bump is otherwise invisible until an upgrade in the field.
var a2aIdentityMapSchemaKeys = map[string][]string{
	"1":  {"account", "grants", "identities", "publish", "serviceAccount", "subscribe", "user", "version"},
	"2":  {"account", "grants", "identities", "narrowing", "publish", "serviceAccount", "subscribe", "user", "version"},
	"3":  {"account", "grants", "identities", "narrowing", "profile", "publish", "serviceAccount", "subscribe", "topics", "user", "version"},
	"4":  {"account", "grants", "identities", "narrowing", "profile", "publish", "serviceAccount", "subscribe", "tier", "topics", "user", "version"},
	"5":  {"account", "grants", "identities", "narrowing", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"6":  {"account", "draining", "grants", "identities", "narrowing", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"7":  {"account", "draining", "grants", "identities", "narrowing", "notAfter", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"8":  {"account", "denyPublish", "denySubscribe", "draining", "grants", "identities", "narrowing", "notAfter", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"9":  {"account", "denyPublish", "denySubscribe", "draining", "grants", "held", "identities", "narrowing", "notAfter", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"10": {"account", "denyPublish", "denySubscribe", "draining", "grants", "held", "identities", "narrowing", "notAfter", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
	"11": {"account", "audience", "denyPublish", "denySubscribe", "draining", "grants", "held", "identities", "narrowing", "notAfter", "profile", "publish", "serviceAccount", "shard", "shards", "subscribe", "tier", "topics", "user", "version"},
}

// The schema constant is the newest version the table records, and each
// version's keys include every key of the one before it: a map shape is only
// ever extended. Two pull requests that each claim the next number for
// different fields meet here (or as a duplicate map key) rather than in a
// callout that refuses the merged map.
// a2aIdentityMapValueOnlySchemas are the versions that add no key but a value
// an older callout refuses, which must still roll the callout (the schema
// annotation on its pod template is what does).
var a2aIdentityMapValueOnlySchemas = map[string]string{
	"10": "the account value CONSOLE (#9208)",
}

func TestTheIdentityMapSchemaTableOnlyGrows(t *testing.T) {
	var versions []int
	for v := range a2aIdentityMapSchemaKeys {
		n, err := strconv.Atoi(v)
		if err != nil {
			t.Fatalf("schema version %q is not a number", v)
		}
		versions = append(versions, n)
	}
	slices.Sort(versions)
	if got := strconv.Itoa(versions[len(versions)-1]); got != a2aIdentityMapSchema {
		t.Errorf("a2aIdentityMapSchema is %q, but the newest version recorded is %s", a2aIdentityMapSchema, got)
	}
	for i := 1; i < len(versions); i++ {
		prev, cur := a2aIdentityMapSchemaKeys[strconv.Itoa(versions[i-1])], a2aIdentityMapSchemaKeys[strconv.Itoa(versions[i])]
		for _, k := range prev {
			if !slices.Contains(cur, k) {
				t.Errorf("schema %d drops %q, which %d had", versions[i], k, versions[i-1])
			}
		}
		if _, valueOnly := a2aIdentityMapValueOnlySchemas[strconv.Itoa(versions[i])]; valueOnly {
			if len(cur) != len(prev) {
				t.Errorf("schema %d is recorded as a value-only change but changes the key set", versions[i])
			}
			continue
		}
		if len(cur) <= len(prev) {
			t.Errorf("schema %d adds no key over %d", versions[i], versions[i-1])
		}
	}
}

// a2aJSONKeys walks a decoded document and collects every object key in it.
func a2aJSONKeys(v any, into map[string]bool) {
	switch t := v.(type) {
	case map[string]any:
		for k, sub := range t {
			into[k] = true
			a2aJSONKeys(sub, into)
		}
	case []any:
		for _, sub := range t {
			a2aJSONKeys(sub, into)
		}
	}
}

// The rendered map's shape matches the schema version the callout pod template
// pins, and that version rolls the callout when it changes.
//
// Adding a field to the identity map is expected to fail this test once. The
// failure is the review: either the new key is safe for an old callout to
// ignore -- it is not, DisallowUnknownFields means every key is breaking -- or
// a2aIdentityMapSchema needs a bump so the upgrade rolls the pods that cannot
// read it.
func TestTheIdentityMapShapeMatchesTheSchemaTheCalloutPodTemplatePins(t *testing.T) {
	agent := a2aTestAgent()
	// With the watchers' submit on, for the audience-keyed entry.
	withTriageWatcherSubmit(agent, true)
	// With a three-to-one run in its pin phase, so the per-run principal and
	// its notAfter are rendered too; the run does not freeze, so the profile
	// below is still in the map.
	agent.Status.BusReplicas = 3
	agent.Status.BusMigration = &agentv1alpha1.BusMigrationStatus{Leg: string(busMigrationShrink), RunID: "3-1", Phase: string(busMigrationPinning),
		StartedAt: metav1.Now(), Deadline: metav1.NewTime(time.Now().Add(time.Hour))}

	// With a profile that has topics, and the dispatcher's bucketed entry
	// with a draining profile and a held one, so every key the renderer can emit is
	// emitted: a map rendered with no profiles would pass on the old schema
	// and roll nothing.
	withDispatcher(t)
	withBucketedGrants(t)
	auditor := testAgentProfile(agent.Namespace, "auditor", func(p *agentv1alpha1.AgentProfile) {
		p.Spec.Bus.PublishTopics = []string{"agent.auditor.findings"}
		p.Spec.Bus.SubscribeTopics = []string{"shared.blueprint"}
	})
	draining := []a2aDispatchProfile{{Name: "gone", Concurrency: 1, Tiers: []string{"read"}, ActiveDeadlineSeconds: 1800,
		Durables: []a2aDispatchDurable{}, DrainingUntil: time.Date(2026, 11, 6, 12, 45, 0, 0, time.UTC)}}
	// And a profile the hold keeps out of the dispatcher, for held.
	newcomer := testAgentProfile(agent.Namespace, "newcomer")
	cms, _, err := buildA2AAuthMapConfigMapsHeld(agent, []agentv1alpha1.AgentProfile{auditor, newcomer}, []agentv1alpha1.AgentProfile{auditor}, draining, nil)
	if err != nil || len(cms) != 1 {
		t.Fatalf("rendering the auth map: %d shards, %v", len(cms), err)
	}
	cm := cms[0]
	var doc any
	if err := json.Unmarshal([]byte(cm.Data[a2aAuthMapKey]), &doc); err != nil {
		t.Fatalf("decoding the rendered auth map: %v", err)
	}
	seen := map[string]bool{}
	a2aJSONKeys(doc, seen)
	got := make([]string, 0, len(seen))
	for k := range seen {
		got = append(got, k)
	}
	slices.Sort(got)

	want, ok := a2aIdentityMapSchemaKeys[a2aIdentityMapSchema]
	if !ok {
		t.Fatalf("a2aIdentityMapSchema is %q, which a2aIdentityMapSchemaKeys does not describe; a bump needs its key set recorded beside it", a2aIdentityMapSchema)
	}
	if !slices.Equal(got, want) {
		t.Errorf("the rendered identity map's keys are %v, and schema %s promises %v.\n"+
			"A key the running callout does not know is a map it refuses while its readiness probe stays green, "+
			"so a field addition needs a2aIdentityMapSchema bumped (which rolls the callout) and a new row in a2aIdentityMapSchemaKeys.",
			got, a2aIdentityMapSchema, want)
	}

	// The constant is only worth anything if it reaches the pod template,
	// which is the thing that actually rolls.
	dep := buildA2ACalloutDeployment(agent, "", 1)
	if got := dep.Spec.Template.ObjectMeta.Annotations[a2aIdentityMapSchemaAnnotation]; got != a2aIdentityMapSchema {
		t.Errorf("the callout pod template's %s annotation is %q, want %q; without it on the TEMPLATE a schema bump changes no pod spec and the old callout is never rolled",
			a2aIdentityMapSchemaAnnotation, got, a2aIdentityMapSchema)
	}
}

// The annotation is on the pod template and not merely on the Deployment: only
// the template is part of the pod spec the Deployment controller diffs, so an
// annotation one level up would look like a fix and roll nothing.
func TestTheSchemaAnnotationIsOnThePodTemplateNotTheDeployment(t *testing.T) {
	dep := buildA2ACalloutDeployment(a2aTestAgent(), "", 1)
	if _, onDeployment := dep.ObjectMeta.Annotations[a2aIdentityMapSchemaAnnotation]; onDeployment {
		if _, onTemplate := dep.Spec.Template.ObjectMeta.Annotations[a2aIdentityMapSchemaAnnotation]; !onTemplate {
			t.Error("the schema annotation is on the Deployment but not its pod template; changing it would roll nothing")
		}
	}
	if len(dep.Spec.Template.ObjectMeta.Annotations) == 0 {
		t.Fatal("the callout pod template carries no annotations at all, so no schema change can roll it")
	}
}

// a2aTestBucketedDispatcherEntry is a sound bucketed dispatcher entry listing
// held, for the render-time check's cases.
func a2aTestBucketedDispatcherEntry(held ...string) a2aAuthMapIdentity {
	id := dispatcherIdentity(a2aTestAgent(), "kubeagents-system", nil, nil)
	return a2aAuthMapIdentity{ServiceAccount: id.serviceAccount, User: id.user, Account: id.account,
		Grants: a2aAuthMapGrants{Publish: id.publish, Subscribe: id.subscribe}, Narrowing: a2aNarrowingDispatcher, Held: held}
}

// The gateway's map entry and its static user deny the same subjects (#5301):
// the entry is live the moment it renders, so a token for the gateway's
// ServiceAccount must be refused wherever the password is, the bound and
// draining profiles' five-token supervisor subjects above all.
func TestTheGatewaysMapEntryDeniesWhatItsStaticUserDenies(t *testing.T) {
	agent := a2aTestAgent()
	withDispatcher(t)
	auditor := testAgentProfile(agent.Namespace, "auditor")
	draining := []a2aDispatchProfile{{Name: "gone", Concurrency: 1, Tiers: []string{"read"}, ActiveDeadlineSeconds: 1800,
		Durables: []a2aDispatchDurable{}, DrainingUntil: time.Date(2026, 11, 6, 12, 45, 0, 0, time.UTC)}}
	profiles := []agentv1alpha1.AgentProfile{auditor}
	doc, err := renderA2AAuthMapDraining(agent, profiles, draining)
	if err != nil {
		t.Fatal(err)
	}
	var deny []string
	for _, id := range doc.Identities {
		if id.User == a2aGatewayUser {
			deny = id.Grants.DenyPublish
		}
	}
	for _, want := range []string{"a2a.tasks.auditor.*.supervisor", "a2a.tasks.gone.*.supervisor"} {
		if !slices.Contains(deny, want) {
			t.Errorf("the gateway's map entry does not deny %q; a token for its ServiceAccount could forge that profile's terminals", want)
		}
	}

	names, _ := dispatcherGrantNames(agent, profiles, draining)
	conf := renderA2AStaticUsers(agent, func(string) string { return "pw" }, a2aAccountControl, names)
	start := strings.Index(conf, "user: "+a2aGatewayUser+"\n")
	if start < 0 {
		t.Fatal("no static gateway block in the render")
	}
	block := conf[start:]
	if end := strings.Index(block, "\n"+a2aUserBlockIndent+"}"); end >= 0 {
		block = block[:end]
	}
	for _, subject := range deny {
		if !strings.Contains(block, `"`+subject+`"`) {
			t.Errorf("the map entry denies %q and the static gateway does not", subject)
		}
	}
	if got, want := strings.Count(block, `"`), 0; got == want {
		t.Fatal("the static gateway block quotes no subjects; the comparison is vacuous")
	}
}
