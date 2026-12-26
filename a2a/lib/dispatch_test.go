package lib

import (
	"bytes"
	"encoding/json"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
)

// The dispatcher's names line up with the subjects they read: a durable's
// filter matches its kind's submissions and nothing else, and the lease
// filter finds a task's lease whichever pod holds it.
func TestTheDispatchNamesMatchWhatTheyRead(t *testing.T) {
	t.Parallel()
	if got := ProfileDurableName("tse", "read", SubmitKindTop); got != "profile-tse-read-top" {
		t.Errorf("durable name = %q", got)
	}
	filter := ProfileDurableFilter("tse", "read", SubmitKindTop)
	if !subjectMatches(filter, TaskSubmitSubject("tse", "read", SubmitKindTop, "t1")) {
		t.Errorf("%s does not match its own submissions", filter)
	}
	for _, other := range []string{
		TaskSubmitSubject("tse", "read", SubmitKindChild, "t1"),
		TaskSubmitSubject("tse", "unattended", SubmitKindTop, "t1"),
		TaskSubmitSubject("other", "read", SubmitKindTop, "t1"),
		TaskInSubject("tse", "t1"),
	} {
		if subjectMatches(filter, other) {
			t.Errorf("%s matches %s", filter, other)
		}
	}
	lease := ProfileLeaseKeyFilter("tse", "read", "t1")
	if !subjectMatches(lease, ProfileLeaseKey("tse", "read", "tse-read-7f9c", "t1")) {
		t.Errorf("%s does not find the task's lease", lease)
	}
	if subjectMatches(lease, ProfileLeaseKey("tse", "read", "tse-read-7f9c", "t2")) {
		t.Errorf("%s finds another task's lease", lease)
	}
}

// subjectMatches is NATS token matching for the * wildcard, enough for these
// names (none uses >).
func subjectMatches(pattern, subject string) bool {
	p, s := strings.Split(pattern, "."), strings.Split(subject, ".")
	if len(p) != len(s) {
		return false
	}
	for i := range p {
		if p[i] != "*" && p[i] != s[i] {
			return false
		}
	}
	return true
}

func validOffer() DispatchMessage {
	return DispatchMessage{
		Type: DispatchOffer, TaskID: "t1", Kind: SubmitKindTop,
		Envelope:     json.RawMessage(`{"taskId":"t1"}`),
		Deadline:     time.Date(2026, 10, 28, 18, 0, 0, 0, time.UTC),
		LeaseSeconds: 90, RenewSeconds: 20, AcceptSeconds: 10,
	}
}

// An offer and an abandon survive the wire, and each malformed one is
// refused with a reason that names what is wrong.
func TestADispatchMessageIsCheckedBothWays(t *testing.T) {
	t.Parallel()
	for _, m := range []DispatchMessage{validOffer(), {Type: DispatchConfirm, TaskID: "t1"}, {Type: DispatchAbandon, TaskID: "t1", Reason: "stopped by the conversation"}} {
		raw, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		var back DispatchMessage
		if err := json.Unmarshal(raw, &back); err != nil {
			t.Fatal(err)
		}
		if err := back.Validate(); err != nil {
			t.Errorf("%s did not survive the wire: %v (%s)", m.Type, err, raw)
		}
	}
	for name, tc := range map[string]struct {
		edit func(*DispatchMessage)
		want string
	}{
		"unknown type":       {func(m *DispatchMessage) { m.Type = "steal" }, "type"},
		"task id with a dot": {func(m *DispatchMessage) { m.TaskID = "a.b" }, "subject token"},
		"bad kind":           {func(m *DispatchMessage) { m.Kind = "grandchild" }, "kind"},
		"no envelope":        {func(m *DispatchMessage) { m.Envelope = nil }, "envelope"},
		"no deadline":        {func(m *DispatchMessage) { m.Deadline = time.Time{} }, "deadline"},
		"no renewal":         {func(m *DispatchMessage) { m.RenewSeconds = 0 }, "renewals"},
		"lease too short":    {func(m *DispatchMessage) { m.LeaseSeconds = 59 }, "renewals"},
		"no accept window":   {func(m *DispatchMessage) { m.AcceptSeconds = 0 }, "accept window"},
		"abandon no reason":  {func(m *DispatchMessage) { *m = DispatchMessage{Type: DispatchAbandon, TaskID: "t1"} }, "reason"},
	} {
		m := validOffer()
		tc.edit(&m)
		if err := m.Validate(); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: Validate = %v, want an error saying %q", name, err, tc.want)
		}
	}
}

// The task credentials (#3889) ride on a confirm only: a confirm carrying
// them survives the wire, and an offer or an abandon carrying either is
// refused.
func TestTaskCredentialsRideOnAConfirmOnly(t *testing.T) {
	t.Parallel()
	confirm := DispatchMessage{Type: DispatchConfirm, TaskID: "t1", TaskCredential: "nats-token", ProxyToken: "proxy-token"}
	raw, err := json.Marshal(confirm)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(raw), `"taskCredential":"nats-token"`) || !strings.Contains(string(raw), `"proxyToken":"proxy-token"`) {
		t.Errorf("the confirm's wire form %s does not name the fields taskCredential and proxyToken", raw)
	}
	var back DispatchMessage
	if err := json.Unmarshal(raw, &back); err != nil {
		t.Fatal(err)
	}
	if err := back.Validate(); err != nil || back.TaskCredential != "nats-token" || back.ProxyToken != "proxy-token" {
		t.Errorf("a confirm with credentials: Validate = %v, back %+v", err, back)
	}
	if bare, _ := json.Marshal(DispatchMessage{Type: DispatchConfirm, TaskID: "t1"}); strings.Contains(string(bare), "taskCredential") || strings.Contains(string(bare), "proxyToken") {
		t.Errorf("a confirm without credentials carries the fields: %s", bare)
	}
	abandon := DispatchMessage{Type: DispatchAbandon, TaskID: "t1", Reason: "stopped"}
	for name, m := range map[string]DispatchMessage{
		"offer with a task credential":   func() DispatchMessage { m := validOffer(); m.TaskCredential = "x"; return m }(),
		"offer with a proxy token":       func() DispatchMessage { m := validOffer(); m.ProxyToken = "x"; return m }(),
		"abandon with a task credential": func() DispatchMessage { m := abandon; m.TaskCredential = "x"; return m }(),
		"abandon with a proxy token":     func() DispatchMessage { m := abandon; m.ProxyToken = "x"; return m }(),
	} {
		if err := m.Validate(); err == nil || !strings.Contains(err.Error(), "confirm only") {
			t.Errorf("%s: Validate = %v, want it refused", name, err)
		}
	}
}

// A decline says why; an accept and a renewal need only the task.
func TestAnAcceptAndARenewalAreChecked(t *testing.T) {
	t.Parallel()
	if err := (DispatchAccept{TaskID: "t1", Accepted: true}).Validate(); err != nil {
		t.Errorf("accept: %v", err)
	}
	if err := (DispatchAccept{TaskID: "t1", Reason: "busy"}).Validate(); err != nil {
		t.Errorf("decline with a reason: %v", err)
	}
	if err := (DispatchAccept{TaskID: "t1"}).Validate(); err == nil {
		t.Error("a decline with no reason was accepted")
	}
	if err := (DispatchAccept{TaskID: "t1", Reason: strings.Repeat("x", DispatchReasonCap+1)}).Validate(); err == nil {
		t.Error("a decline with an over-long reason was accepted")
	}
	if err := (LeaseRenewal{TaskID: "t1"}).Validate(); err != nil {
		t.Errorf("renewal: %v", err)
	}
	var final LeaseRenewal
	if err := json.Unmarshal([]byte(`{"taskId":"t1","final":true}`), &final); err != nil || !final.Final || final.Validate() != nil {
		t.Errorf("a final renewal = %+v, %v", final, err)
	}
	if raw, _ := json.Marshal(LeaseRenewal{TaskID: "t1"}); strings.Contains(string(raw), "final") {
		t.Errorf("an ordinary renewal carries final: %s", raw)
	}
	if err := (LeaseRenewal{TaskID: ""}).Validate(); err == nil {
		t.Error("a renewal naming no task was accepted")
	}
	// The state is optional both ways: an old final renewal decodes with
	// none, a renewal with none sends none, and a state this side does not
	// know still validates, so neither end refuses the other.
	if final.State != "" {
		t.Errorf("an old final renewal decoded state %q", final.State)
	}
	if raw, _ := json.Marshal(LeaseRenewal{TaskID: "t1", Final: true}); strings.Contains(string(raw), "state") {
		t.Errorf("a renewal with no state carries one: %s", raw)
	}
	var stated LeaseRenewal
	if err := json.Unmarshal([]byte(`{"taskId":"t1","final":true,"state":"some-future-state"}`), &stated); err != nil || stated.State != "some-future-state" || stated.Validate() != nil {
		t.Errorf("a final renewal with an unknown state = %+v, %v", stated, err)
	}
}

// An accept says that its worker restarts its container after each task only
// when the worker set that: the key is restartsAfterTask, the JSON of each
// other accept does not have the key, and an accept with the key reads back
// and passes the checks.
func TestAnAcceptSaysThatItsWorkerRestartsAfterEachTaskOnlyWhenSet(t *testing.T) {
	t.Parallel()
	raw, err := json.Marshal(DispatchAccept{TaskID: "t1", Accepted: true})
	if err != nil || string(raw) != `{"taskId":"t1","accepted":true}` {
		t.Errorf("an accept of a worker that did not set it = %s (%v), want no key for it", raw, err)
	}
	raw, err = json.Marshal(DispatchAccept{TaskID: "t1", Accepted: true, RestartsAfterTask: true})
	if err != nil || string(raw) != `{"taskId":"t1","accepted":true,"restartsAfterTask":true}` {
		t.Errorf("an accept of a worker that set it = %s (%v), want the key restartsAfterTask", raw, err)
	}
	var back DispatchAccept
	if err := json.Unmarshal(raw, &back); err != nil || !back.RestartsAfterTask || back.Validate() != nil {
		t.Errorf("that accept reads back as %+v (%v, %v)", back, err, back.Validate())
	}
}

// A lease is expired only once ExpiresAt plus the grace has passed.
func TestALeaseExpiresAfterItsGrace(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 10, 28, 18, 0, 0, 0, time.UTC)
	l := LeaseRecord{ExpiresAt: at}
	if l.Expired(at, 0) {
		t.Error("expired at ExpiresAt itself")
	}
	if !l.Expired(at.Add(time.Second), 0) {
		t.Error("not expired a second past ExpiresAt with no grace")
	}
	if l.Expired(at.Add(30*time.Second), time.Minute) {
		t.Error("expired inside the grace")
	}
	if !l.Expired(at.Add(61*time.Second), time.Minute) {
		t.Error("not expired past the grace")
	}
}

// A tombstone is expired whatever its ExpiresAt, is told from a running
// lease by FinishedAt alone, and round-trips; a running record carries no
// finishedAt at all.
func TestATombstoneIsFinishedAndNeverLive(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 10, 28, 18, 0, 0, 0, time.UTC)
	tomb := LeaseRecord{TaskID: "t1", Pod: "tse-0", ExpiresAt: at.Add(time.Hour), FinishedAt: at}
	if !tomb.Finished() || !tomb.Expired(at, 0) || !tomb.Expired(at, 24*time.Hour) {
		t.Errorf("a tombstone with a future expiry: finished %v, expired %v", tomb.Finished(), tomb.Expired(at, 0))
	}
	stale := LeaseRecord{TaskID: "t1", Pod: "tse-0", ExpiresAt: at.Add(-time.Hour)}
	if stale.Finished() || !stale.Expired(at, 0) {
		t.Error("an expired running lease reads as a tombstone")
	}
	raw, err := json.Marshal(tomb)
	if err != nil {
		t.Fatal(err)
	}
	var back LeaseRecord
	if err := json.Unmarshal(raw, &back); err != nil || !back.FinishedAt.Equal(at) || !strings.Contains(string(raw), `"finishedAt"`) {
		t.Errorf("tombstone round trip: %s -> %+v, %v", raw, back, err)
	}
	if raw, _ := json.Marshal(stale); strings.Contains(string(raw), "finishedAt") {
		t.Errorf("a running record carries finishedAt: %s", raw)
	}
}

// Validate refuses a record that names no task or pod, and a running lease
// with no expiry; the refused-pod token is taken only on a tombstone.
func TestALeaseRecordIsValidated(t *testing.T) {
	t.Parallel()
	at := time.Date(2026, 10, 28, 18, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		name string
		rec  LeaseRecord
		ok   bool
	}{
		{"running", LeaseRecord{TaskID: "t1", Pod: "tse-0", ExpiresAt: at}, true},
		{"tombstone", LeaseRecord{TaskID: "t1", Pod: "tse-0", FinishedAt: at}, true},
		{"refusal tombstone", LeaseRecord{TaskID: "t1", Pod: ProfileLeaseRefusedPod, FinishedAt: at}, true},
		{"tombstone with no task", LeaseRecord{Pod: "tse-0", FinishedAt: at}, false},
		{"running with no task", LeaseRecord{Pod: "tse-0", ExpiresAt: at}, false},
		{"tombstone with no pod", LeaseRecord{TaskID: "t1", FinishedAt: at}, false},
		{"running on the refused pod", LeaseRecord{TaskID: "t1", Pod: ProfileLeaseRefusedPod, ExpiresAt: at}, false},
		{"running with no expiry", LeaseRecord{TaskID: "t1", Pod: "tse-0"}, false},
	} {
		if err := tc.rec.Validate(); (err == nil) != tc.ok {
			t.Errorf("%s: Validate = %v, want ok %v", tc.name, err, tc.ok)
		}
	}
}

// A card with the routing fields round-trips, and one without them (what
// the operator published before) still parses as an agent card.
func TestAProfileCardCarriesItsRoutingFields(t *testing.T) {
	t.Parallel()
	full := `{"name":"tse","description":"Diagnoses GKE cluster problems.","tiers":["read"],` +
		`"parameters":[{"name":"project","required":true},{"name":"location","required":true},{"name":"cluster","required":true}]}`
	var c AgentCard
	if err := json.Unmarshal([]byte(full), &c); err != nil {
		t.Fatal(err)
	}
	if c.Name != "tse" || len(c.Tiers) != 1 || len(c.Parameters) != 3 || !c.Parameters[2].Required || c.ClusterRef != nil {
		t.Errorf("card = %+v", c)
	}
	pinned := `{"name":"prod-a","clusterRef":{"projectId":"p","location":"us-central1","cluster":"a"}}`
	if err := json.Unmarshal([]byte(pinned), &c); err != nil || c.ClusterRef == nil || c.ClusterRef.Cluster != "a" {
		t.Errorf("pinned card = %+v, %v", c, err)
	}
	for _, payload := range []string{full, pinned, `{"name":"old"}`} {
		if err := validatePayload(KindAgentCard, "", json.RawMessage(payload)); err != nil {
			t.Errorf("%s: %v", payload, err)
		}
	}
}

func validDispatchConfig() DispatchConfig {
	return DispatchConfig{
		Version: "v1", Namespace: "kubeagents-system", ProfileNamespace: "kubeagents-system-profiles",
		Ceiling: 6, InteractiveReserve: 2, ChildReserve: 2,
		LeaseSeconds: 90, RenewSeconds: 20, RestartGraceSeconds: 60, AcceptTimeoutSeconds: 10,
		Profiles: []DispatchProfile{{
			Name: "tse", Tiers: []string{"read"}, Concurrency: 2, QueueTimeoutSeconds: 3600, ActiveDeadlineSeconds: 1800,
			Parameters: []ProfileParameter{{Name: "cluster", Required: true}},
		}},
	}
}

// The dispatcher refuses a config it can't run on, and each refusal names
// the field.
func TestADispatchConfigIsChecked(t *testing.T) {
	t.Parallel()
	if err := validDispatchConfig().Validate(); err != nil {
		t.Fatalf("a good config: %v", err)
	}
	jobs := validDispatchConfig()
	jobs.Profiles = append([]DispatchProfile(nil), jobs.Profiles...)
	jobs.Profiles[0].JobTemplateRef = &DispatchJobTemplateRef{Hash: "06ecfba171668118"}
	jobs.JobLabels = map[string]string{"app.kubernetes.io/part-of": "kube-agents", DispatchJobLabel: "true", "plain": ""}
	if err := jobs.Validate(); err != nil {
		t.Errorf("a config with a Job template and labels: %v", err)
	}
	one := validDispatchConfig()
	one.Ceiling, one.ChildReserve, one.InteractiveReserve = 1, 0, 0
	if err := one.Validate(); err != nil {
		t.Errorf("a ceiling of 1 with no child reserve: %v", err)
	}
	for name, tc := range map[string]struct {
		edit func(*DispatchConfig)
		want string
	}{
		"no namespace":                  {func(c *DispatchConfig) { c.Namespace = "" }, "namespace"},
		"no ceiling":                    {func(c *DispatchConfig) { c.Ceiling = 0 }, "ceiling"},
		"reserve at ceiling":            {func(c *DispatchConfig) { c.ChildReserve = 6 }, "childReserve"},
		"reserve of a 1 ceiling":        {func(c *DispatchConfig) { c.Ceiling, c.ChildReserve, c.InteractiveReserve = 1, 0, 1 }, "interactiveReserve"},
		"reserves fill the ceiling":     {func(c *DispatchConfig) { c.Ceiling, c.ChildReserve, c.InteractiveReserve = 4, 2, 2 }, "reserved for neither"},
		"short lease":                   {func(c *DispatchConfig) { c.LeaseSeconds = 59 }, "three renewals"},
		"short grace":                   {func(c *DispatchConfig) { c.RestartGraceSeconds = 39 }, "two renewals"},
		"no accept timeout":             {func(c *DispatchConfig) { c.AcceptTimeoutSeconds = 0 }, "acceptTimeoutSeconds"},
		"overflowing job start":         {func(c *DispatchConfig) { c.JobStartSeconds = 10_000_000_000 }, "over"},
		"bad job label key":             {func(c *DispatchConfig) { c.JobLabels = map[string]string{"-bad": "x"} }, "jobLabels"},
		"bad job label value":           {func(c *DispatchConfig) { c.JobLabels = map[string]string{"app": "has space"} }, "jobLabels"},
		"overflowing stop grace":        {func(c *DispatchConfig) { c.StopGraceSeconds = MaxDispatchSeconds + 1 }, "over"},
		"overflowing cooldown":          {func(c *DispatchConfig) { c.BreakerCooldownSeconds = MaxDispatchSeconds + 1 }, "over"},
		"overflowing deadline":          {func(c *DispatchConfig) { c.Profiles[0].ActiveDeadlineSeconds = MaxDispatchSeconds + 1 }, "over"},
		"duplicate profile":             {func(c *DispatchConfig) { c.Profiles = append(c.Profiles, c.Profiles[0]) }, "twice"},
		"no concurrency":                {func(c *DispatchConfig) { c.Profiles[0].Concurrency = 0 }, "concurrency"},
		"job template ref with no hash": {func(c *DispatchConfig) { c.Profiles[0].JobTemplateRef = &DispatchJobTemplateRef{} }, "jobTemplateRef"},
	} {
		c := validDispatchConfig()
		c.Profiles = append([]DispatchProfile(nil), c.Profiles...)
		tc.edit(&c)
		if err := c.Validate(); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s: Validate = %v, want an error saying %q", name, err, tc.want)
		}
	}
}

// The pool selector names the worker component, the profile and the tier, so
// it can't pick up a ServiceAccount's labels or another tier's pods.
func TestThePoolSelectorNamesTheWorkerComponentProfileAndTier(t *testing.T) {
	t.Parallel()
	want := "kubeagents.x-k8s.io/a2a-component=agentprofile-worker,kubeagents.x-k8s.io/agentprofile=tse,kubeagents.x-k8s.io/agentprofile-tier=read"
	if got := ProfilePoolSelector("tse", "read"); got != want {
		t.Errorf("selector = %q, want %q", got, want)
	}
}

// The dispatch config the operator renders (its fixture, written by the
// operator's tests) decodes into DispatchConfig and passes the dispatcher's
// own checks: the operator module can't import this one, so this is what
// holds the two sets of JSON names equal.
func TestTheOperatorsDispatchConfigDecodesAndValidates(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile("testdata/rendered-dispatch-config.json")
	if err != nil {
		t.Fatalf("%v\nRegenerate with: go test ./internal/controller/ -run 'Fixture' -update (in k8s-operator)", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var cfg DispatchConfig
	if err := dec.Decode(&cfg); err != nil {
		t.Fatalf("the operator's dispatch config does not decode strictly: %v", err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("the operator's dispatch config fails the dispatcher's checks: %v", err)
	}
	if len(cfg.Profiles) != 1 || cfg.Profiles[0].Name != "tse" || len(cfg.Profiles[0].Parameters) != 3 || len(cfg.Profiles[0].DerivedDurables()) != 2 || !cfg.Profiles[0].RepositoryReads {
		t.Errorf("profiles = %+v", cfg.Profiles)
	}
	if !cfg.Profiles[0].ScriptsOnly {
		t.Error("scriptsOnly didn't decode: the operator's JSON name and lib's differ")
	}
	if cfg.Version == "" || cfg.Namespace == "" || cfg.ProfileNamespace != cfg.Namespace+"-profiles" {
		t.Errorf("version %q, namespace %q, profile namespace %q", cfg.Version, cfg.Namespace, cfg.ProfileNamespace)
	}
	// The operator can't import lib, so this is what holds the submit
	// stream's max age it renders (the operator's own test ties that to the
	// stream it provisions) equal to ProfileSubmitRetention, the floor the
	// dispatcher keeps tombstones for: a change to either is a deliberate
	// edit of both (#4813). The raised-then-lowered case is #4948.
	if got := time.Duration(cfg.SubmitRetentionSeconds) * time.Second; got != ProfileSubmitRetention {
		t.Errorf("the operator renders a submit retention of %v; ProfileSubmitRetention is %v", got, ProfileSubmitRetention)
	}
}

// The durable the operator makes and the pool labels it renders (its
// fixture, written by the operator's tests) agree with this package's
// constants, and the durable passes SubscribeHeld's checks: the operator
// can't import lib, so this is what holds its copies of the held mark, the
// AckWait and the labels equal to these.
// tests/test_held_config_tampered_parity.py keeps both heldConfigTampered
// declarations (signature through closing brace) byte-identical.
func TestTheOperatorsHeldDurableIsOneSubscribeHeldBinds(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile("testdata/rendered-held-durable.json")
	if err != nil {
		t.Fatalf("%v\nRegenerate with: go test ./internal/controller/ -run 'Fixture' -update (in k8s-operator)", err)
	}
	var doc struct {
		Stream        string            `json:"stream"`
		Durable       string            `json:"durable"`
		Filter        string            `json:"filter"`
		AckPolicy     string            `json:"ackPolicy"`
		AckWait       string            `json:"ackWait"`
		MaxAckPending int               `json:"maxAckPending"`
		Metadata      map[string]string `json:"metadata"`
		PoolLabels    map[string]string `json:"poolLabels"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&doc); err != nil {
		t.Fatal(err)
	}
	if doc.Stream != ProfileSubmitStream || doc.Durable != ProfileDurableName("tse", "read", SubmitKindTop) || doc.Filter != ProfileDurableFilter("tse", "read", SubmitKindTop) {
		t.Errorf("stream %q durable %q filter %q, want lib's names", doc.Stream, doc.Durable, doc.Filter)
	}
	ackWait, err := time.ParseDuration(doc.AckWait)
	if err != nil || ackWait != DefaultHeldAckWait {
		t.Errorf("the operator's AckWait %q is not DefaultHeldAckWait %v", doc.AckWait, DefaultHeldAckWait)
	}
	if doc.Metadata[heldMarkerKey] != heldMarkerValue || len(doc.Metadata) != 1 {
		t.Errorf("the operator's mark %v is not %s=%s", doc.Metadata, heldMarkerKey, heldMarkerValue)
	}
	cc := jetstream.ConsumerConfig{
		Durable: doc.Durable, FilterSubject: doc.Filter, AckPolicy: jetstream.AckExplicitPolicy,
		MaxAckPending: doc.MaxAckPending, AckWait: ackWait, Metadata: doc.Metadata,
		DeliverPolicy: jetstream.DeliverAllPolicy, ReplayPolicy: jetstream.ReplayInstantPolicy,
	}
	if doc.AckPolicy != "explicit" || cc.MaxAckPending < 1 || heldConfigTampered(cc) != "" {
		t.Errorf("the operator's durable fails SubscribeHeld's checks: ack %q, cap %d, tampered %q", doc.AckPolicy, cc.MaxAckPending, heldConfigTampered(cc))
	}
	want := map[string]string{ProfileComponentLabel: ProfileWorkerComponent, ProfileNameLabel: "tse", ProfileTierLabel: "read"}
	for k, v := range want {
		if doc.PoolLabels[k] != v {
			t.Errorf("pool label %s = %q, want %q (lib.ProfilePoolSelector selects on it)", k, doc.PoolLabels[k], v)
		}
	}
	if len(doc.PoolLabels) != len(want) {
		t.Errorf("pool labels %v, want exactly %v", doc.PoolLabels, want)
	}
}

// A negative submission retention is refused, and so is one past
// MaxSubmitRetention, whose seconds would overflow a time.Duration well
// before they mean anything; zero is an operator that predates the field.
func TestDispatchConfigRefusesARetentionOutOfRange(t *testing.T) {
	t.Parallel()
	base := DispatchConfig{Namespace: "ns", ProfileNamespace: "ns-profiles", Ceiling: 6, LeaseSeconds: 90, RenewSeconds: 20, RestartGraceSeconds: 60, AcceptTimeoutSeconds: 10}
	if err := base.Validate(); err != nil {
		t.Fatalf("the base config: %v", err)
	}
	neg := base
	neg.SubmitRetentionSeconds = -1
	if err := neg.Validate(); err == nil || !strings.Contains(err.Error(), "submitRetentionSeconds") {
		t.Errorf("a negative retention = %v, want refused", err)
	}
	longest := base
	longest.SubmitRetentionSeconds = int(MaxSubmitRetention / time.Second)
	if err := longest.Validate(); err != nil {
		t.Errorf("the longest retention: %v", err)
	}
	for _, seconds := range []int{int(MaxSubmitRetention/time.Second) + 1, 27670112510} {
		long := base
		long.SubmitRetentionSeconds = seconds
		if err := long.Validate(); err == nil || !strings.Contains(err.Error(), "submitRetentionSeconds") {
			t.Errorf("a retention of %ds = %v, want refused", seconds, err)
		}
	}
}

// A draining profile (#5074) has left the install: it derives no durables,
// so nothing new is dispatched for it, until DrainingUntil. A live profile
// derives one per (tier, kind).
func TestADrainingProfileHasNoDurablesAndALiveOneDoes(t *testing.T) {
	t.Parallel()
	profile := DispatchProfile{Name: "tse", Tiers: []string{"read"}, Concurrency: 2}
	until := time.Date(2026, 11, 6, 12, 0, 0, 0, time.UTC)
	for name, tc := range map[string]struct {
		until    time.Time
		durables int
	}{
		"live":     {time.Time{}, 2},
		"draining": {until, 0},
	} {
		p := profile
		p.DrainingUntil = tc.until
		cfg := DispatchConfig{Namespace: "ns", ProfileNamespace: "ns-profiles", Ceiling: 6, LeaseSeconds: 90, RenewSeconds: 20,
			RestartGraceSeconds: 60, AcceptTimeoutSeconds: 10, Profiles: []DispatchProfile{p}}
		if err := cfg.Validate(); err != nil {
			t.Errorf("%s: Validate = %v", name, err)
		}
		if p.Draining() != !tc.until.IsZero() || len(p.DerivedDurables()) != tc.durables {
			t.Errorf("%s: Draining() = %v, %d durables", name, p.Draining(), len(p.DerivedDurables()))
		}
	}
}

// The operator's render with a draining profile (its fixture, written by the
// operator's tests) decodes strictly into DispatchConfig and passes
// Validate: the profile is listed draining, with no durables (#5074).
func TestTheOperatorsDrainingDispatchConfigDecodesAndValidates(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile("testdata/rendered-dispatch-config-draining.json")
	if err != nil {
		t.Fatalf("%v\nRegenerate with: go test ./internal/controller/ -run 'Draining' -update (in k8s-operator)", err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var cfg DispatchConfig
	if err := dec.Decode(&cfg); err != nil {
		t.Fatalf("the operator's draining dispatch config does not decode strictly: %v", err)
	}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("the operator's draining dispatch config fails the dispatcher's checks: %v", err)
	}
	var draining, live int
	for _, p := range cfg.Profiles {
		if p.Draining() {
			draining++
			if len(p.DerivedDurables()) != 0 {
				t.Errorf("draining profile %s derives durables %v", p.Name, p.DerivedDurables())
			}
		} else {
			live++
		}
	}
	if draining != 1 || live != 1 {
		t.Errorf("%d draining and %d live profiles, want one each", draining, live)
	}
}

// A profile's scripts are checked as the CRD writes them (#5622): a name
// that's a subject token, once; a path under the script root with no "." or
// ".." segment, no empty segment and no shell metacharacter; and a timeout
// within the profile's deadline. A bad one fails the whole config, which the
// dispatcher then doesn't take.
func TestADispatchConfigsScriptsAreChecked(t *testing.T) {
	t.Parallel()
	script := func(name, path string, timeout int) func(*DispatchConfig) {
		return func(c *DispatchConfig) {
			c.Profiles[0].Scripts = []DispatchScript{{Name: name, Path: path, TimeoutSeconds: timeout}}
		}
	}
	good := validDispatchConfig()
	script("stall-watch", ScriptRoot+"helpers/stall_watch.py", 1800)(&good)
	if err := good.Validate(); err != nil {
		t.Fatalf("a good script: %v", err)
	}
	if sc, ok := good.Profiles[0].Script("stall-watch"); !ok || sc.Path != ScriptRoot+"helpers/stall_watch.py" {
		t.Errorf("Script(stall-watch) = %+v, %v", sc, ok)
	}
	if _, ok := good.Profiles[0].Script("other"); ok {
		t.Error("Script found a script the profile doesn't list")
	}
	for name, edit := range map[string]func(*DispatchConfig){
		"name not a token":      script("stall.watch", ScriptRoot+"a.py", 60),
		"relative path":         script("s", "helpers/a.py", 60),
		"outside the root":      script("s", "/usr/bin/env", 60),
		"root's sibling":        script("s", "/opt/kube-agents/scriptsx/a.py", 60),
		"the root itself":       script("s", ScriptRoot, 60),
		"dot-dot segment":       script("s", ScriptRoot+"../../bin/sh", 60),
		"dot-dot inside":        script("s", ScriptRoot+"a/../b.py", 60),
		"dot segment":           script("s", ScriptRoot+"./a.py", 60),
		"empty segment":         script("s", ScriptRoot+"a//b.py", 60),
		"trailing slash":        script("s", ScriptRoot+"a/", 60),
		"shell metacharacter":   script("s", ScriptRoot+"a.py;id", 60),
		"space":                 script("s", ScriptRoot+"a b.py", 60),
		"newline":               script("s", ScriptRoot+"a.py\n", 60),
		"no timeout":            script("s", ScriptRoot+"a.py", 0),
		"timeout over deadline": script("s", ScriptRoot+"a.py", 1801),
		"listed twice": func(c *DispatchConfig) {
			sc := DispatchScript{Name: "s", Path: ScriptRoot + "a.py", TimeoutSeconds: 60}
			c.Profiles[0].Scripts = []DispatchScript{sc, sc}
		},
	} {
		c := validDispatchConfig()
		c.Profiles = append([]DispatchProfile(nil), c.Profiles...)
		edit(&c)
		if err := c.Validate(); err == nil || !strings.Contains(err.Error(), "script") {
			t.Errorf("%s: Validate = %v, want a script error", name, err)
		}
	}
}

// The script root and path shape are the AgentProfile CRD's, so a path the
// API server admits is one the dispatcher takes: a CRD path its config check
// refused would stop the dispatcher taking any new config at all.
func TestScriptPathIsTheCRDs(t *testing.T) {
	t.Parallel()
	crd, err := os.ReadFile("../../charts/kube-agents/crds/kubeagents.x-k8s.io_agentprofiles.yaml")
	if err != nil {
		t.Fatal(err)
	}
	if want := "pattern: " + ScriptPath.String(); !strings.Contains(string(crd), want) {
		t.Errorf("the AgentProfile CRD has no %q", want)
	}
	if !strings.HasPrefix(ScriptPath.String(), "^"+ScriptRoot) {
		t.Errorf("ScriptPath %s doesn't start at ScriptRoot %s", ScriptPath, ScriptRoot)
	}
}

// A script rides on a confirm only, and only one that could run: a name
// that's a subject token, a path under the script root, and a timeout
// (#5622). The worker checks the message before it reads the script.
func TestADispatchMessagesScriptIsChecked(t *testing.T) {
	t.Parallel()
	good := &DispatchScript{Name: "stall-watch", Path: ScriptRoot + "stall_watch.py", TimeoutSeconds: 60}
	if err := (DispatchMessage{Type: DispatchConfirm, TaskID: "t1", Script: good}).Validate(); err != nil {
		t.Fatalf("a confirm with a good script: %v", err)
	}
	for name, m := range map[string]DispatchMessage{
		"on an offer": {Type: DispatchOffer, TaskID: "t1", Kind: SubmitKindTop, Envelope: json.RawMessage(`{}`),
			Deadline: time.Now(), LeaseSeconds: 90, RenewSeconds: 20, AcceptSeconds: 10, Script: good},
		"on an abandon":      {Type: DispatchAbandon, TaskID: "t1", Reason: "x", Script: good},
		"a path outside":     {Type: DispatchConfirm, TaskID: "t1", Script: &DispatchScript{Name: "s", Path: "/bin/sh", TimeoutSeconds: 60}},
		"a dot-dot path":     {Type: DispatchConfirm, TaskID: "t1", Script: &DispatchScript{Name: "s", Path: ScriptRoot + "../x", TimeoutSeconds: 60}},
		"a dotted name":      {Type: DispatchConfirm, TaskID: "t1", Script: &DispatchScript{Name: "s.x", Path: ScriptRoot + "a.py", TimeoutSeconds: 60}},
		"no timeout":         {Type: DispatchConfirm, TaskID: "t1", Script: &DispatchScript{Name: "s", Path: ScriptRoot + "a.py"}},
		"an endless timeout": {Type: DispatchConfirm, TaskID: "t1", Script: &DispatchScript{Name: "s", Path: ScriptRoot + "a.py", TimeoutSeconds: MaxDispatchSeconds + 1}},
	} {
		if err := m.Validate(); err == nil || !strings.Contains(err.Error(), "script") {
			t.Errorf("%s: Validate = %v, want a script error", name, err)
		}
	}
}

// A Job template reference needs a hash; with one, the profile runs as Jobs.
func TestAJobTemplateRefNeedsAHash(t *testing.T) {
	t.Parallel()
	ok := validDispatchConfig()
	ok.Profiles[0].JobTemplateRef = &DispatchJobTemplateRef{Hash: "06ecfba171668118"}
	if err := ok.Validate(); err != nil {
		t.Fatalf("a well-formed reference was refused: %v", err)
	}
	if !ok.Profiles[0].HasJobTemplate("unattended") {
		t.Error("a profile naming a template doesn't run as Jobs")
	}
	for name, ref := range map[string]*DispatchJobTemplateRef{"no hash": {}, "bad hash": {Hash: "has space"}} {
		cfg := validDispatchConfig()
		cfg.Profiles[0].JobTemplateRef = ref
		if err := cfg.Validate(); err == nil {
			t.Errorf("%s: refused nothing", name)
		}
	}
	if (DispatchProfile{}).HasJobTemplate("unattended") {
		t.Error("a profile with no template runs as Jobs")
	}
}

// profileSupervisorForm is empty or "profile" (#5301), and the subject a
// config gives a profile's terminal follows it.
func TestTheSupervisorFormIsEmptyOrProfile(t *testing.T) {
	t.Parallel()
	c := validDispatchConfig()
	if got := c.SupervisorSubjectFor("tse", "t1"); got != TaskSupervisorSubject("tse", "t1") {
		t.Errorf("unset form: %q", got)
	}
	c.ProfileSupervisorForm = ProfileSupervisorFormProfile
	if err := c.Validate(); err != nil {
		t.Errorf("the profile form was refused: %v", err)
	}
	if got := c.SupervisorSubjectFor("tse", "t1"); got != ProfileSupervisorSubject("tse", "t1") {
		t.Errorf("profile form: %q", got)
	}
	c.ProfileSupervisorForm = "six"
	if err := c.Validate(); err == nil {
		t.Error("an unknown profileSupervisorForm validated")
	}
}

// A per-tier reference covers each live tier and no draining one; one that
// isn't per tier is the unattended-mode tier's alone,
// which the caller holds the tier to (#5646).
func TestHasJobTemplateIsPerTierOnlyUnderAPerTierReference(t *testing.T) {
	t.Parallel()
	perTier := DispatchProfile{Name: "tse", Tiers: []string{"read", "unattended"},
		DrainingTiers:  []DrainingTier{{Tier: "triage", Until: time.Now().Add(time.Hour)}},
		JobTemplateRef: &DispatchJobTemplateRef{Hash: "h", PerTier: true}}
	legacy := DispatchProfile{Name: "tse", Tiers: []string{"read", "unattended"}, JobTemplateRef: &DispatchJobTemplateRef{Hash: "h"}}
	for _, c := range []struct {
		name    string
		p       DispatchProfile
		tier    string
		has     bool
		perTier bool
	}{
		{"per tier, read", perTier, "read", true, true},
		{"per tier, unattended", perTier, "unattended", true, true},
		{"per tier, draining", perTier, "triage", false, true},
		{"per tier, unknown", perTier, "nope", false, true},
		{"unattended only", legacy, "read", true, false},
		// Not held to the profile's tiers: the caller holds the tier to the
		// unattended side, as before per-tier templates.
		{"unattended only, a tier the profile doesn't list", legacy, "batch", true, false},
		{"none", DispatchProfile{Name: "tse", Tiers: []string{"read"}}, "read", false, false},
	} {
		if got := c.p.HasJobTemplate(c.tier); got != c.has {
			t.Errorf("%s: HasJobTemplate(%s) = %v, want %v", c.name, c.tier, got, c.has)
		}
		if got := c.p.JobTemplatesPerTier(); got != c.perTier {
			t.Errorf("%s: JobTemplatesPerTier = %v, want %v", c.name, got, c.perTier)
		}
	}
}

// A lease record says whether its task ran on a Job, and one that didn't
// writes no key, so a dispatcher one image behind reads it as before.
func TestALeaseRecordSaysItRanOnAJob(t *testing.T) {
	t.Parallel()
	raw, err := json.Marshal(LeaseRecord{TaskID: "t", OnJob: true})
	if err != nil {
		t.Fatal(err)
	}
	var back LeaseRecord
	if err := json.Unmarshal(raw, &back); err != nil || !back.OnJob {
		t.Fatalf("round trip %s: %+v, %v", raw, back, err)
	}
	raw, _ = json.Marshal(LeaseRecord{TaskID: "t"})
	if strings.Contains(string(raw), "onJob") {
		t.Errorf("a pool task's record %s carries onJob", raw)
	}
}
