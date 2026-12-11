package authcallout

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"
)

// The worker key check, read through authorize: what a profile pod's
// connection must present, and when the pod's one key is set or changed. The
// fakes stand in for the API server; workerkey_kube_test.go covers the client
// that talks to it.

const (
	workerKeyNamespace = "kubeagents-system"
	workerPodIP        = "10.8.3.17"
	otherPodIP         = "10.8.9.40"
	workerKeyNonce     = "nonce-of-this-connect"
)

// workerKeyT0 is when every replica of the callout became current in these
// tests; containers start relative to it.
var workerKeyT0 = time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)

type fakeWorkerKeyClient struct {
	mu      sync.Mutex
	pods    map[string]WorkerPod
	records map[string]WorkerKeyRecord
	version int

	podErr    error
	recordErr error
	writeErr  error
	// beforeWrite runs once, before the next create or update is applied: a
	// test uses it to let another replica write first.
	beforeWrite func(c *fakeWorkerKeyClient)

	podReads, recordReads, writes int
}

func newFakeWorkerKeyClient() *fakeWorkerKeyClient {
	return &fakeWorkerKeyClient{pods: map[string]WorkerPod{}, records: map[string]WorkerKeyRecord{}}
}

func (c *fakeWorkerKeyClient) Pod(_ context.Context, namespace, name string) (WorkerPod, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.podReads++
	if c.podErr != nil {
		return WorkerPod{}, c.podErr
	}
	if namespace != workerKeyNamespace {
		return WorkerPod{}, fmt.Errorf("pod read in namespace %q", namespace)
	}
	p, ok := c.pods[name]
	if !ok {
		return WorkerPod{}, fmt.Errorf("pod %q not found", name)
	}
	return p, nil
}

func (c *fakeWorkerKeyClient) Record(_ context.Context, _, podUID string) (WorkerKeyRecord, bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.recordReads++
	if c.recordErr != nil {
		return WorkerKeyRecord{}, false, c.recordErr
	}
	r, ok := c.records[podUID]
	return r, ok, nil
}

// put writes a record as another replica would, with a new version.
func (c *fakeWorkerKeyClient) put(podUID, key string, at time.Time) {
	c.version++
	c.records[podUID] = WorkerKeyRecord{PublicKey: key, WrittenAt: at, ResourceVersion: fmt.Sprint(c.version)}
}

func (c *fakeWorkerKeyClient) hook() {
	if h := c.beforeWrite; h != nil {
		c.beforeWrite = nil
		h(c)
	}
}

func (c *fakeWorkerKeyClient) CreateRecord(_ context.Context, _ string, pod WorkerPod, rec WorkerKeyRecord) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.hook()
	if c.writeErr != nil {
		return c.writeErr
	}
	if _, ok := c.records[pod.UID]; ok {
		return ErrWorkerKeyRecordExists
	}
	c.writes++
	c.put(pod.UID, rec.PublicKey, rec.WrittenAt)
	return nil
}

func (c *fakeWorkerKeyClient) UpdateRecord(_ context.Context, _ string, pod WorkerPod, rec WorkerKeyRecord) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.hook()
	if c.writeErr != nil {
		return c.writeErr
	}
	cur, ok := c.records[pod.UID]
	if !ok || cur.ResourceVersion != rec.ResourceVersion {
		return ErrWorkerKeyRecordChanged
	}
	c.writes++
	c.put(pod.UID, rec.PublicKey, rec.WrittenAt)
	return nil
}

func (c *fakeWorkerKeyClient) key(podUID string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.records[podUID].PublicKey
}

// setWorker replaces the worker container the pod status shows.
func (c *fakeWorkerKeyClient) setWorker(name string, running bool, startedAt time.Time) {
	c.mu.Lock()
	defer c.mu.Unlock()
	p := c.pods[name]
	p.WorkerRunning, p.WorkerStartedAt = running, startedAt
	c.pods[name] = p
}

type fakeCalloutPeers struct {
	mu         sync.Mutex
	since      time.Time
	known      bool
	currentNow bool
	nowErr     error
	lists      int
	// sinceAfterList, when set, is the start of the series from the next
	// list on: the list of a decision started a new series.
	sinceAfterList time.Time
}

func (p *fakeCalloutPeers) CurrentSince() (time.Time, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.since, p.known
}

func (p *fakeCalloutPeers) CurrentNow(context.Context) (bool, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.lists++
	if !p.sinceAfterList.IsZero() {
		p.since = p.sinceAfterList
	}
	return p.currentNow, p.nowErr
}

type workerKeyEnv struct {
	svc    *Service
	client *fakeWorkerKeyClient
	peers  *fakeCalloutPeers
	now    time.Time
}

// newWorkerKeyEnv is a callout whose replicas have all been current since
// workerKeyT0, and auditorPod1 with a worker container that started a minute
// after that: a new pod whose first connection may set its key.
func newWorkerKeyEnv(t *testing.T) *workerKeyEnv {
	t.Helper()
	env := &workerKeyEnv{
		client: newFakeWorkerKeyClient(),
		peers:  &fakeCalloutPeers{since: workerKeyT0, known: true, currentNow: true},
		now:    workerKeyT0.Add(2 * time.Minute),
	}
	env.client.pods[auditorPod1] = WorkerPod{
		Name: auditorPod1, UID: auditorPod1UID, IPs: []string{workerPodIP},
		WorkerRunning: true, WorkerStartedAt: workerKeyT0.Add(time.Minute),
	}
	env.svc = newWorkerKeyService(t, env.client, env.peers, func() time.Time { return env.now })
	return env
}

func newWorkerKeyService(t *testing.T, client WorkerKeyClient, peers CalloutPeers, now func() time.Time) *Service {
	t.Helper()
	issuerKP, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatalf("CreateAccount: %v", err)
	}
	issuerSeed, _ := issuerKP.Seed()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	store := NewStore(log)
	if err := store.Update([]byte(profileMap)); err != nil {
		t.Fatalf("loading the identity map: %v", err)
	}
	validator, err := NewTokenValidator(tokenReviewer(profileTokens(), nil), testAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	svc, err := NewService(store, validator, Config{
		IssuerSeed:         string(issuerSeed),
		ReservedPrincipals: renderedFixtureAuthUsers(t),
		ReservedAddressees: renderedFixtureAddressees(t),
		WorkerKeys:         &WorkerKeys{Client: client, Peers: peers},
		Now:                now,
	}, log)
	if err != nil {
		t.Fatalf("NewService: %v", err)
	}
	return svc
}

func newWorkerKey(t *testing.T) (nkeys.KeyPair, string) {
	t.Helper()
	kp, err := nkeys.CreateUser()
	if err != nil {
		t.Fatalf("CreateUser: %v", err)
	}
	pub, _ := kp.PublicKey()
	return kp, pub
}

// workerConnect is the authorization request of a connection that presents
// token, signs the nonce with kp and comes from host.
func workerConnect(t *testing.T, token string, kp nkeys.KeyPair, host string) *jwt.AuthorizationRequestClaims {
	t.Helper()
	req := &jwt.AuthorizationRequestClaims{}
	req.ConnectOptions.Token = token
	req.ClientInformation.Host = host
	if kp != nil {
		pub, _ := kp.PublicKey()
		sig, err := kp.Sign([]byte(workerKeyNonce))
		if err != nil {
			t.Fatalf("Sign: %v", err)
		}
		req.ConnectOptions.Nkey = pub
		req.ConnectOptions.SignedNonce = base64.RawURLEncoding.EncodeToString(sig)
		req.ClientInformation.Nonce = workerKeyNonce
	}
	return req
}

func (e *workerKeyEnv) connect(t *testing.T, kp nkeys.KeyPair, host string) error {
	t.Helper()
	_, err := e.svc.authorize(context.Background(), workerConnect(t, tokenAuditorPod1, kp, host))
	return err
}

func mustRefuse(t *testing.T, err error, want string) {
	t.Helper()
	if err == nil {
		t.Fatalf("the connection was admitted; want a refusal with %q", want)
	}
	if !strings.Contains(err.Error(), want) {
		t.Fatalf("refused with %q; want it to say %q", err, want)
	}
}

func mustAdmit(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatalf("the connection was refused: %v", err)
	}
}

// A new pod's first connection sets the pod's key, and the same key connects
// again without another write.
func TestWorkerKey_TheFirstConnectOfANewPodSetsItsKey(t *testing.T) {
	env := newWorkerKeyEnv(t)
	kp, pub := newWorkerKey(t)

	mustAdmit(t, env.connect(t, kp, workerPodIP))
	if got := env.client.key(auditorPod1UID); got != pub {
		t.Fatalf("the record holds %q, want the worker's key %q", got, pub)
	}
	mustAdmit(t, env.connect(t, kp, workerPodIP))
	if env.client.writes != 1 {
		t.Fatalf("%d writes for two connections with one key, want 1", env.client.writes)
	}
}

func TestWorkerKey_AConnectWithNoKeyIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	mustRefuse(t, env.connect(t, nil, workerPodIP), "presents no signed key")
	if env.client.podReads != 0 || env.client.writes != 0 {
		t.Fatalf("a connection with no key cost %d pod reads and %d writes, want none", env.client.podReads, env.client.writes)
	}
}

func TestWorkerKey_AWrongSignatureIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	kp, _ := newWorkerKey(t)
	other, _ := newWorkerKey(t)

	req := workerConnect(t, tokenAuditorPod1, kp, workerPodIP)
	sig, _ := other.Sign([]byte(workerKeyNonce))
	req.ConnectOptions.SignedNonce = base64.RawURLEncoding.EncodeToString(sig)
	_, err := env.svc.authorize(context.Background(), req)
	mustRefuse(t, err, "signature is not its key's")

	// A signature over another connection's nonce is not this connection's.
	req = workerConnect(t, tokenAuditorPod1, kp, workerPodIP)
	req.ClientInformation.Nonce = "another-nonce"
	_, err = env.svc.authorize(context.Background(), req)
	mustRefuse(t, err, "signature is not its key's")

	if env.client.writes != 0 {
		t.Fatalf("a bad signature wrote a record")
	}
}

// A key is never set from an address that is not the pod's, whatever the
// record holds, and the record's own key is refused from there too.
func TestWorkerKey_AnotherAddressIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, _ := newWorkerKey(t)
	outside, _ := newWorkerKey(t)

	mustRefuse(t, env.connect(t, outside, otherPodIP), "does not come from an address of the pod")
	mustAdmit(t, env.connect(t, worker, workerPodIP))
	mustRefuse(t, env.connect(t, outside, otherPodIP), "does not come from an address of the pod")

	// After a restart of the worker container, still not from elsewhere.
	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(2 * time.Minute)
	mustRefuse(t, env.connect(t, outside, otherPodIP), "does not come from an address of the pod")
}

func TestWorkerKey_TheKeyOfTheRecordFromAnotherAddressIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, worker, workerPodIP))
	mustRefuse(t, env.connect(t, worker, otherPodIP), "does not come from an address of the pod")
	mustRefuse(t, env.connect(t, worker, ""), "does not come from an address of the pod")
}

// A second key from the same container is refused: the container started
// before the record was written.
func TestWorkerKey_ASecondKeyInTheSameContainerIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, workerPub := newWorkerKey(t)
	second, _ := newWorkerKey(t)

	mustAdmit(t, env.connect(t, worker, workerPodIP))
	env.now = env.now.Add(time.Hour)
	mustRefuse(t, env.connect(t, second, workerPodIP), "is not the key of the pod")
	if got := env.client.key(auditorPod1UID); got != workerPub {
		t.Fatalf("the record changed to %q", got)
	}
}

// A new worker container changes the key once; a later key from that same
// container is refused again.
func TestWorkerKey_ANewContainerChangesTheKeyOneTime(t *testing.T) {
	env := newWorkerKeyEnv(t)
	first, _ := newWorkerKey(t)
	next, nextPub := newWorkerKey(t)
	later, _ := newWorkerKey(t)

	mustAdmit(t, env.connect(t, first, workerPodIP))

	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(time.Minute + time.Second)
	mustAdmit(t, env.connect(t, next, workerPodIP))
	if got := env.client.key(auditorPod1UID); got != nextPub {
		t.Fatalf("the record holds %q, want the new worker's key", got)
	}
	// The worker before it lost the pod.
	mustRefuse(t, env.connect(t, first, workerPodIP), "is not the key of the pod")
	mustRefuse(t, env.connect(t, later, workerPodIP), "is not the key of the pod")
}

func TestWorkerKey_ARestartInsideTheMarginIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	first, _ := newWorkerKey(t)
	next, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, first, workerPodIP))

	env.client.setWorker(auditorPod1, true, env.now.Add(DefaultWorkerKeyMargin))
	env.now = env.now.Add(DefaultWorkerKeyMargin + time.Second)
	mustRefuse(t, env.connect(t, next, workerPodIP), "is not the key of the pod")

	env.client.setWorker(auditorPod1, true, env.now.Add(DefaultWorkerKeyMargin))
	env.now = env.now.Add(DefaultWorkerKeyMargin + time.Second)
	mustAdmit(t, env.connect(t, next, workerPodIP))
}

// While a replica of another version is among the callout's pods, no key is
// set or changed; the key the record already has still connects.
func TestWorkerKey_NoKeyIsSetWhileAReplicaIsNotCurrent(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, worker, workerPodIP))

	env.peers.known = false
	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(2 * time.Minute)
	next, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, next, workerPodIP), "does not know yet since when every replica of this service is of this version")

	// A pod with no record at all is no different.
	fresh := newWorkerKeyEnv(t)
	fresh.peers.known = false
	mustRefuse(t, fresh.connect(t, next, workerPodIP), "does not know yet since when every replica of this service is of this version")
	if fresh.client.writes != 0 {
		t.Fatalf("a record was written while a replica was not current")
	}
}

func TestWorkerKey_AMatchNeedsNoEnforcingSince(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, worker, workerPodIP))

	// The replica restarted: its series is new, or not there yet.
	env.peers.known, env.peers.currentNow = false, false
	lists := env.peers.lists
	mustAdmit(t, env.connect(t, worker, workerPodIP))
	if env.peers.lists != lists {
		t.Fatalf("a matching key cost a list of the callout's pods")
	}
}

// A container that started before every replica was current never gets a
// key: not with no record, and not as a key change.
func TestWorkerKey_ContainerOlderThanEnforcingSinceIsRefused(t *testing.T) {
	for name, started := range map[string]time.Duration{
		"before the series":            -time.Minute,
		"inside the margin after it":   DefaultWorkerKeyMargin,
		"at the start of the series":   0,
		"long before it (the upgrade)": -time.Hour,
	} {
		t.Run(name, func(t *testing.T) {
			env := newWorkerKeyEnv(t)
			env.client.setWorker(auditorPod1, true, workerKeyT0.Add(started))
			kp, _ := newWorkerKey(t)
			mustRefuse(t, env.connect(t, kp, workerPodIP), "started before every replica of this service was of this version")
			if env.client.writes != 0 {
				t.Fatalf("a record was written for an old container")
			}
		})
	}
}

func TestWorkerKey_KeyChangeNeedsAContainerNewerThanEnforcingSince(t *testing.T) {
	env := newWorkerKeyEnv(t)
	first, firstPub := newWorkerKey(t)
	mustAdmit(t, env.connect(t, first, workerPodIP))

	// A container that started after the record's write and before the start
	// of the current series of lists.
	started := env.now.Add(time.Hour)
	env.client.setWorker(auditorPod1, true, started)
	env.peers.since = started.Add(time.Minute)
	env.now = started.Add(2 * time.Minute)

	other, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, other, workerPodIP), "started before every replica of this service was of this version")
	if got := env.client.key(auditorPod1UID); got != firstPub {
		t.Fatalf("the record changed to %q", got)
	}
}

// A series that ended between the two reads of one decision sets no key, also
// when the decision's own list is clean and started a new series: the start
// that the decision compared the container with is not the start any more.
func TestWorkerKey_ASeriesThatChangedDuringTheDecisionSetsNoKey(t *testing.T) {
	env := newWorkerKeyEnv(t)
	env.peers.sinceAfterList = env.peers.since.Add(time.Second)
	kp, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, kp, workerPodIP), "the replicas of this service changed during this decision")
	if env.client.writes != 0 {
		t.Fatalf("a record was written with the start of a series that had ended")
	}

	// The same connect with one series through the whole decision is admitted.
	whole := newWorkerKeyEnv(t)
	mustAdmit(t, whole.connect(t, kp, workerPodIP))
}

// The newest list of the decision itself decides, also when the series still
// looks whole.
func TestWorkerKey_TheListOfTheDecisionRefuses(t *testing.T) {
	env := newWorkerKeyEnv(t)
	env.peers.currentNow = false
	kp, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, kp, workerPodIP), "not every replica of this service is of this version")

	env.peers.currentNow, env.peers.nowErr = true, errors.New("the API server did not answer")
	mustRefuse(t, env.connect(t, kp, workerPodIP), "list this service's replicas")
	if env.client.writes != 0 {
		t.Fatalf("a record was written without a current list")
	}
}

// A pod status that is late refuses, and the same connection is admitted
// once the status shows the running container.
func TestWorkerKey_ALateStatusRefusesAndALaterTryIsAdmitted(t *testing.T) {
	env := newWorkerKeyEnv(t)
	kp, _ := newWorkerKey(t)
	started := workerKeyT0.Add(time.Minute)

	env.client.setWorker(auditorPod1, false, time.Time{})
	mustRefuse(t, env.connect(t, kp, workerPodIP), "no running worker container")

	p := env.client.pods[auditorPod1]
	p.IPs = nil
	p.WorkerRunning, p.WorkerStartedAt = true, started
	env.client.pods[auditorPod1] = p
	mustRefuse(t, env.connect(t, kp, workerPodIP), "does not come from an address of the pod")

	p.IPs = []string{workerPodIP}
	env.client.pods[auditorPod1] = p
	mustAdmit(t, env.connect(t, kp, workerPodIP))

	// After a restart the status still shows the container before. A
	// connection with a new key is refused until the status shows the new
	// container.
	next, _ := newWorkerKey(t)
	env.now = env.now.Add(time.Hour)
	mustRefuse(t, env.connect(t, next, workerPodIP), "is not the key of the pod")
	env.client.setWorker(auditorPod1, true, env.now.Add(-time.Minute))
	mustAdmit(t, env.connect(t, next, workerPodIP))
}

// A pod whose worker container is not running has no admitted connection,
// also with the record's key.
func TestWorkerKey_APodWithNoRunningWorkerContainerIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, worker, workerPodIP))

	env.client.setWorker(auditorPod1, false, time.Time{})
	mustRefuse(t, env.connect(t, worker, workerPodIP), "no running worker container")
}

// The record holds the key of a worker container that has ended. The test
// checks each connection after that, and that a later new container sets its
// own key.
func TestWorkerKey_AKeyOfAnEndedContainerAdmitsNobody(t *testing.T) {
	env := newWorkerKeyEnv(t)
	first, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, first, workerPodIP))

	// A connect with another key, decided when the status shows the next
	// container.
	ended, endedPub := newWorkerKey(t)
	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(time.Minute + time.Second)
	mustAdmit(t, env.connect(t, ended, workerPodIP))
	if got := env.client.key(auditorPod1UID); got != endedPub {
		t.Fatalf("the record holds %q", got)
	}

	// A connection with that key from another address is refused. A
	// connection of the new worker is refused too: its container did not
	// start after that write.
	mustRefuse(t, env.connect(t, ended, otherPodIP), "does not come from an address of the pod")
	second, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, second, workerPodIP), "is not the key of the pod")

	// The container after it sets its own key.
	third, thirdPub := newWorkerKey(t)
	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(time.Minute + time.Second)
	mustAdmit(t, env.connect(t, third, workerPodIP))
	if got := env.client.key(auditorPod1UID); got != thirdPub {
		t.Fatalf("the record holds %q, want the newest worker's key", got)
	}
	// The key the record had before is refused from the pod as well.
	mustRefuse(t, env.connect(t, ended, workerPodIP), "is not the key of the pod")
}

// Every connection reads the record: a key the record had before is refused
// at a replica that once admitted it.
func TestWorkerKey_AKeyThatTheRecordHadBeforeIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	old, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, old, workerPodIP))
	mustAdmit(t, env.connect(t, old, workerPodIP))

	// Another replica changed the record for the next container.
	next, nextPub := newWorkerKey(t)
	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.client.put(auditorPod1UID, nextPub, env.now.Add(time.Minute+time.Second))
	env.now = env.now.Add(time.Hour)

	mustRefuse(t, env.connect(t, old, workerPodIP), "is not the key of the pod")
	mustAdmit(t, env.connect(t, next, workerPodIP))
}

// Two decisions for one pod at once: the one that loses the write reads the
// record again and is judged against what the winner wrote.
func TestWorkerKey_ALostUpdateReadsAgain(t *testing.T) {
	env := newWorkerKeyEnv(t)
	first, _ := newWorkerKey(t)
	mustAdmit(t, env.connect(t, first, workerPodIP))

	env.client.setWorker(auditorPod1, true, env.now.Add(time.Minute))
	env.now = env.now.Add(time.Minute + time.Second)
	worker, workerPub := newWorkerKey(t)
	late, _ := newWorkerKey(t)

	// The new worker's write lands between the late decision's read and its
	// update.
	env.client.beforeWrite = func(c *fakeWorkerKeyClient) { c.put(auditorPod1UID, workerPub, env.now) }
	mustRefuse(t, env.connect(t, late, workerPodIP), "is not the key of the pod")
	if got := env.client.key(auditorPod1UID); got != workerPub {
		t.Fatalf("the record holds %q, want the worker's key", got)
	}
	mustAdmit(t, env.connect(t, worker, workerPodIP))
}

func TestWorkerKey_TwoCreatesGiveOneRecord(t *testing.T) {
	env := newWorkerKeyEnv(t)
	worker, workerPub := newWorkerKey(t)

	// The worker's two connections reach two replicas at once: the second
	// create finds the first one's record, with its own key.
	env.client.beforeWrite = func(c *fakeWorkerKeyClient) { c.put(auditorPod1UID, workerPub, env.now) }
	mustAdmit(t, env.connect(t, worker, workerPodIP))
	if env.client.writes != 0 {
		t.Fatalf("the losing create wrote %d records", env.client.writes)
	}

	// With another key it loses and is refused.
	other := newWorkerKeyEnv(t)
	late, _ := newWorkerKey(t)
	other.client.beforeWrite = func(c *fakeWorkerKeyClient) { c.put(auditorPod1UID, workerPub, other.now) }
	mustRefuse(t, other.connect(t, late, workerPodIP), "is not the key of the pod")
}

// Two replicas with different series: the one that has watched since before
// the container started sets the key; the one that started later refuses,
// and admits the key once the record has it.
func TestWorkerKey_TwoReplicasWithDifferentEnforcingSince(t *testing.T) {
	env := newWorkerKeyEnv(t)
	restarted := &fakeCalloutPeers{since: env.now.Add(-time.Second), known: true, currentNow: true}
	second := newWorkerKeyService(t, env.client, restarted, func() time.Time { return env.now })
	kp, _ := newWorkerKey(t)
	req := workerConnect(t, tokenAuditorPod1, kp, workerPodIP)

	_, err := second.authorize(context.Background(), req)
	mustRefuse(t, err, "started before every replica of this service was of this version")
	mustAdmit(t, env.connect(t, kp, workerPodIP))
	_, err = second.authorize(context.Background(), req)
	mustAdmit(t, err)
}

func TestWorkerKey_EachClientErrorRefuses(t *testing.T) {
	boom := errors.New("the API server did not answer")
	for name, tc := range map[string]struct {
		break_ func(c *fakeWorkerKeyClient)
		want   string
	}{
		"the pod read":    {func(c *fakeWorkerKeyClient) { c.podErr = boom }, "read the pod"},
		"the record read": {func(c *fakeWorkerKeyClient) { c.recordErr = boom }, "read the pod's key record"},
		"the write":       {func(c *fakeWorkerKeyClient) { c.writeErr = boom }, "write the pod's key record"},
	} {
		t.Run(name, func(t *testing.T) {
			env := newWorkerKeyEnv(t)
			tc.break_(env.client)
			kp, _ := newWorkerKey(t)
			mustRefuse(t, env.connect(t, kp, workerPodIP), tc.want)
		})
	}
}

// The pod read back must be the pod the token is bound to: a new pod under
// an old pod's name is another pod.
func TestWorkerKey_APodWithAnotherUIDIsRefused(t *testing.T) {
	env := newWorkerKeyEnv(t)
	p := env.client.pods[auditorPod1]
	p.UID = "uid-of-a-newer-pod"
	env.client.pods[auditorPod1] = p
	kp, _ := newWorkerKey(t)
	mustRefuse(t, env.connect(t, kp, workerPodIP), "not the pod the token is bound to")
}

// The task connection presents the pod's token, the task credential and the
// key, and gets the same check.
func TestWorkerKey_TheTaskConnectionIsCheckedToo(t *testing.T) {
	env := newWorkerKeyEnv(t)
	req := workerConnect(t, tokenAuditorPod1, nil, workerPodIP)
	req.ConnectOptions.Password = "a-task-credential"
	_, err := env.svc.authorize(context.Background(), req)
	mustRefuse(t, err, "presents no signed key")

	// With the key, the refusal is the task credential's own.
	kp, _ := newWorkerKey(t)
	req = workerConnect(t, tokenAuditorPod1, kp, workerPodIP)
	req.ConnectOptions.Password = "a-task-credential"
	_, err = env.svc.authorize(context.Background(), req)
	mustRefuse(t, err, "task credential that was refused")
	if env.client.key(auditorPod1UID) == "" {
		t.Fatalf("the task connection's key check did not run before the task credential's")
	}
}

// The key check applies to a profile pod only. The decision for a session pod
// and for a mapped identity does not change, and it costs no pod read.
func TestWorkerKey_OtherIdentitiesAreNotChecked(t *testing.T) {
	env := newWorkerKeyEnv(t)
	for _, token := range []string{tokenPodA, gatewayToken} {
		if _, err := env.svc.authorize(context.Background(), workerConnect(t, token, nil, otherPodIP)); err != nil {
			t.Fatalf("%s was refused: %v", token, err)
		}
	}
	if env.client.podReads != 0 {
		t.Fatalf("an identity that is no profile pod cost %d pod reads", env.client.podReads)
	}
}

func TestWorkerKey_TheServiceNeedsAClientAndPeers(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	store := NewStore(log)
	validator, err := NewTokenValidator(tokenReviewer(profileTokens(), nil), testAudience)
	if err != nil {
		t.Fatalf("NewTokenValidator: %v", err)
	}
	issuerKP, _ := nkeys.CreateAccount()
	seed, _ := issuerKP.Seed()
	build := func(wk *WorkerKeys) error {
		_, err := NewService(store, validator, Config{
			IssuerSeed:         string(seed),
			ReservedPrincipals: renderedFixtureAuthUsers(t),
			ReservedAddressees: renderedFixtureAddressees(t),
			WorkerKeys:         wk,
		}, log)
		return err
	}
	// The same config with a client and peers is accepted, so each refusal
	// below is for the part that its case leaves out.
	if err := build(&WorkerKeys{Client: newFakeWorkerKeyClient(), Peers: &fakeCalloutPeers{}}); err != nil {
		t.Fatalf("NewService refused a client and peers: %v", err)
	}
	for name, tc := range map[string]struct {
		wk   *WorkerKeys
		want string
	}{
		"no client": {&WorkerKeys{Peers: &fakeCalloutPeers{}}, "needs a client and the callout's peers"},
		"no peers":  {&WorkerKeys{Client: newFakeWorkerKeyClient()}, "needs a client and the callout's peers"},
		"a negative margin": {
			&WorkerKeys{Client: newFakeWorkerKeyClient(), Peers: &fakeCalloutPeers{}, Margin: -time.Second},
			"margin -1s is negative",
		},
	} {
		if err := build(tc.wk); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: NewService = %v, want an error with %q", name, err, tc.want)
		}
	}
}
