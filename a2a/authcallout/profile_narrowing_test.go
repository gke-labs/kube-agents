package authcallout

import (
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
	workeradapter "github.com/gke-labs/kube-agents/a2a/worker-adapter"
)

// Profile narrowing, against a real nats-server enforcing a real minted JWT,
// the same way session_integration_test.go proves session narrowing. The
// property: every pod of one AgentProfile publishes as the profile, and no pod
// reaches another pod's consumers or inbox, another profile's or a session's
// task plane, or a topic its profile did not name.

const (
	auditorSA = "system:serviceaccount:kubeagents-system:agentprofile-auditor"
	clusterSA = "system:serviceaccount:kubeagents-system:agentprofile-cluster-a"

	auditor = "auditor"
	cluster = "cluster-a"

	auditorPod1 = "auditor-task-1-x7k2p"
	auditorPod2 = "auditor-task-2-q9m4z"
	clusterPod  = "cluster-a-task-3-b2c4d"

	tokenAuditorPod1 = "token-for-the-auditor-profile-sa-bound-to-pod-one-padded-out"
	tokenAuditorPod2 = "token-for-the-auditor-profile-sa-bound-to-pod-two-padded-out"
	tokenAuditorNone = "token-for-the-auditor-profile-sa-bound-to-no-pod-padded-out"
	tokenAuditorDots = "token-for-the-auditor-profile-sa-pod-name-has-dots-padded-ok"
	tokenClusterPod  = "token-for-the-cluster-a-profile-sa-bound-to-its-pod-padded-o"

	auditorPublishTopic   = "agent.auditor.findings"
	auditorSubscribeTopic = "shared.blueprint"
)

// profileMap carries the stage-prop gateway from sessionMap (it creates the
// streams), the session entry, and two profile entries: one with topics, one
// with none (the cluster agent's shape, `bus: {}`).
const profileMap = `{
  "version": "profile-itest-1",
  "identities": [
    {
      "serviceAccount": "system:serviceaccount:kubeagents-system:agent-a2a-gateway",
      "user": "gateway",
      "account": "TRUSTED",
      "grants": {
        "publish": ["a2a.tasks.>", "$JS.API.>", "_INBOX.gateway.>"],
        "subscribe": ["a2a.tasks.>", "_INBOX.gateway.>"]
      }
    },
    {
      "serviceAccount": "system:serviceaccount:kubeagents-system:agent-a2a-session",
      "user": "session",
      "account": "APP",
      "narrowing": "pod",
      "grants": {"publish": [], "subscribe": []}
    },
    {
      "serviceAccount": "system:serviceaccount:kubeagents-system:agentprofile-auditor",
      "user": "profile-auditor",
      "account": "APP",
      "narrowing": "profile",
      "profile": "auditor",
      "tier": "read",
      "topics": {"publish": ["agent.auditor.findings"], "subscribe": ["shared.blueprint"]},
      "grants": {"publish": [], "subscribe": []}
    },
    {
      "serviceAccount": "system:serviceaccount:kubeagents-system:agentprofile-cluster-a",
      "user": "profile-cluster-a",
      "account": "APP",
      "narrowing": "profile",
      "profile": "cluster-a",
      "grants": {"publish": [], "subscribe": []}
    }
  ]
}`

func profileTokens() map[string]Attested {
	return map[string]Attested{
		gatewayToken:     {ServiceAccount: "system:serviceaccount:kubeagents-system:agent-a2a-gateway"},
		tokenPodA:        {ServiceAccount: sessionSA, PodName: podA, PodUID: "uid-a"},
		tokenAuditorPod1: {ServiceAccount: auditorSA, PodName: auditorPod1, PodUID: "uid-p1"},
		tokenAuditorPod2: {ServiceAccount: auditorSA, PodName: auditorPod2, PodUID: "uid-p2"},
		tokenAuditorNone: {ServiceAccount: auditorSA},
		tokenAuditorDots: {ServiceAccount: auditorSA, PodName: "auditor.task.1", PodUID: "uid-pd"},
		tokenClusterPod:  {ServiceAccount: clusterSA, PodName: clusterPod, PodUID: "uid-c"},
	}
}

// Everything a profile pod's own connection does works: the hand-off and the
// lease of its own (profile, tier, pod), its inbox, and exactly its profile's
// topics. It reaches no task subject: it is refused the profile's events and
// input, and each consumer on TASKS under its pod name. A task's subjects are
// the task connection's (TestATaskConnectionReachesItsTaskAndNoOther).
func TestAProfilePodReachesEverythingItsOwnWorkNeeds(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	nc, violations := h.connectAs(t, auditorPod1, tokenAuditorPod1)

	checkPublish(t, nc, violations, map[string]bool{
		lib.TaskEventsSubject(auditor, "task-1"): true,
		lib.TaskInSubject(auditor, "task-1"):     true,

		consumerSubject("CREATE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerOrigin)) + "." + lib.TaskInSubject(auditor, "*"):          true,
		consumerSubject("CREATE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerIn)) + "." + lib.TaskInSubject(auditor, "*"):              true,
		consumerSubject("CREATE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerEvents)) + "." + lib.TaskEventsSubject(auditor, "*"):      true,
		consumerSubject("CREATE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerEvents)) + "." + lib.TaskEventsSubject(auditor, "task-1"): true,
		consumerSubject("CREATE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerIn)) + "." + lib.TaskInSubject(auditor, "task-1"):         true,
		consumerSubject("MSG.NEXT", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerIn)):                                                    true,
		consumerSubject("INFO", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerOrigin)):                                                    true,
		consumerSubject("DELETE", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerEvents)):                                                  true,

		// The dispatcher hand-off and the lease, at the entry's tier, for
		// this pod alone (#3655).
		lib.DispatchAcceptSubject(auditor, "read", auditorPod1):       false,
		lib.DispatchLeaseSubject(auditor, "read", auditorPod1):        false,
		lib.DispatchAcceptSubject(auditor, "unattended", auditorPod1): true,
		lib.DispatchLeaseSubject(auditor, "unattended", auditorPod1):  true,
		lib.DispatchAcceptSubject(auditor, "read", auditorPod2):       true,
		// A renewal on another pod's subject is refused at the bus.
		lib.DispatchLeaseSubject(auditor, "read", auditorPod2): true,
		// No grant on the lease bucket: a put on any key, with a rollup
		// header, would purge every lease.
		lib.ProfileLeaseSubject(lib.ProfileLeaseKey(auditor, "read", auditorPod1, "task-1")): true,
		"$JS.API.STREAM.INFO.KV_" + lib.ProfileLeaseBucket:                                   true,

		"a2a.topics." + auditorPublishTopic:                                                      false,
		"$JS.API.STREAM.INFO." + lib.StreamTopicsState:                                           false,
		"$JS.API.STREAM.INFO." + lib.StreamTopicsJournal:                                         false,
		"$JS.API.DIRECT.GET." + lib.StreamTopicsState + ".a2a.topics." + auditorSubscribeTopic:   false,
		"$JS.API.DIRECT.GET." + lib.StreamTopicsJournal + ".a2a.topics." + auditorSubscribeTopic: false,

		"_INBOX." + auditorPod1 + ".reply-1": false,
	})

	for _, subject := range []string{"_INBOX." + auditorPod1 + ".>", "a2a.topics." + auditorSubscribeTopic, lib.DispatchSubject(auditor, "read", auditorPod1)} {
		if subscribeRefused(t, nc, violations, subject) {
			t.Errorf("subscribe %s was refused; a profile pod needs its inbox, its subscribed topics and its dispatch subject", subject)
		}
	}
	for _, subject := range []string{lib.DispatchSubject(auditor, "unattended", auditorPod1), lib.DispatchSubject(auditor, "read", auditorPod2)} {
		if !subscribeRefused(t, nc, violations, subject) {
			t.Errorf("subscribe %s was allowed; a worker's dispatch subject is its own tier's and pod's", subject)
		}
	}
}

// The refusals, one row per plane a profile pod must not reach.
func TestAProfilePodIsRefusedEverythingBeyondItsProfile(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	nc, violations := h.connectAs(t, auditorPod1, tokenAuditorPod1)

	checkPublish(t, nc, violations, map[string]bool{
		// Another profile's and a session's task plane.
		lib.TaskEventsSubject(cluster, "task-3"): true,
		lib.TaskEventsSubject(podA, "task-a"):    true,

		// Its own profile's input and supervisor subjects: the requester
		// writes the first, the janitor the second.
		lib.TaskInSubject(auditor, "task-1"):         true,
		lib.TaskSupervisorSubject(auditor, "task-1"): true,

		// Its sibling pod's consumers and inbox: same profile, same
		// ServiceAccount, different pod.
		consumerSubject("MSG.NEXT", lib.SessionConsumerName(auditorPod2, lib.SessionConsumerIn)): true,
		consumerSubject("DELETE", lib.SessionConsumerName(auditorPod2, lib.SessionConsumerIn)):   true,
		"_INBOX." + auditorPod2 + ".reply-1":                                                     true,

		// A consumer named for the profile rather than the pod: the shape a
		// static entry would have had to grant, shared by every pod.
		consumerSubject("CREATE", lib.SessionConsumerName(auditor, lib.SessionConsumerIn)) + "." + lib.TaskInSubject(auditor, "*"): true,

		// The gateway's durable and the stream-level reads that are not
		// subject-scoped.
		consumerSubject("MSG.NEXT", relayDurable): true,
		consumerSubject("DELETE", relayDurable):   true,
		"$JS.API.STREAM.INFO.TASKS":               true,
		"$JS.API.STREAM.MSG.GET.TASKS":            true,
		"$JS.API.DIRECT.GET.TASKS":                true,
		"$JS.API.STREAM.DELETE.TASKS":             true,

		// Topics it was not granted, and reads of them.
		"a2a.topics." + auditorSubscribeTopic:                                            true,
		"a2a.topics.shared.annotations":                                                  true,
		"$JS.API.DIRECT.GET." + lib.StreamTopicsState + ".a2a.topics.shared.annotations": true,
		"$JS.API.DIRECT.GET." + lib.StreamTopicsState + ".>":                             true,

		// The directory: the operator publishes cards, never an agent.
		"a2a.agents." + auditor: true,

		// The capability path, which sessions hold and profile pods do not
		// (yet): see profile_narrowing.go.
		"a2a.cap.verify." + auditorPod1: true,
	})

	for _, subject := range []string{"a2a.tasks.>", lib.TaskInSubject(auditor, "*"), "_INBOX." + auditorPod2 + ".>", "a2a.topics.>", ">"} {
		if !subscribeRefused(t, nc, violations, subject) {
			t.Errorf("subscribe %s was allowed; a profile pod subscribes to its inbox and its topics only", subject)
		}
	}
}

// A pod connection creates no consumer on TASKS under its pod name, whatever
// the filter: another addressee's subjects, the whole task plane, or one task
// of its own profile.
func TestAProfilePodConnectionCreatesNoConsumerOnTasks(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	nc, violations := h.connectAs(t, auditorPod1, tokenAuditorPod1)

	own := lib.SessionConsumerName(auditorPod1, lib.SessionConsumerIn)
	checkPublish(t, nc, violations, map[string]bool{
		consumerSubject("CREATE", own) + "." + lib.TaskInSubject(cluster, "*"): true,
		consumerSubject("CREATE", own) + "." + lib.TaskInSubject(podA, "*"):    true,
		consumerSubject("CREATE", own) + ".a2a.tasks.>":                        true,
		consumerSubject("CREATE", own) + "." + lib.TaskInSubject(auditor, "t"): true,
	})
}

// Two pods of one profile hold their own hand-off each, and each is refused
// the other's: its accept, its lease and its inbox. Neither reaches a task
// subject of the profile on its pod connection.
func TestTwoPodsOfOneProfileHoldTheirOwnHandOffAndNoTaskSubject(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	a, aViolations := h.connectAs(t, auditorPod1, tokenAuditorPod1)
	b, bViolations := h.connectAs(t, auditorPod2, tokenAuditorPod2)

	checkPublish(t, a, aViolations, map[string]bool{
		lib.DispatchAcceptSubject(auditor, "read", auditorPod1):                                  false,
		lib.DispatchAcceptSubject(auditor, "read", auditorPod2):                                  true,
		lib.DispatchLeaseSubject(auditor, "read", auditorPod2):                                   true,
		"_INBOX." + auditorPod2 + ".r":                                                           true,
		lib.TaskEventsSubject(auditor, "t1"):                                                     true,
		consumerSubject("INFO", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerOrigin)): true,
		consumerSubject("INFO", lib.SessionConsumerName(auditorPod2, lib.SessionConsumerOrigin)): true,
	})
	checkPublish(t, b, bViolations, map[string]bool{
		lib.DispatchAcceptSubject(auditor, "read", auditorPod2):                                  false,
		lib.DispatchAcceptSubject(auditor, "read", auditorPod1):                                  true,
		lib.DispatchLeaseSubject(auditor, "read", auditorPod1):                                   true,
		"_INBOX." + auditorPod1 + ".r":                                                           true,
		lib.TaskEventsSubject(auditor, "t2"):                                                     true,
		consumerSubject("INFO", lib.SessionConsumerName(auditorPod2, lib.SessionConsumerOrigin)): true,
		consumerSubject("INFO", lib.SessionConsumerName(auditorPod1, lib.SessionConsumerOrigin)): true,
	})
}

// A profile with no topics (`bus: {}`) and no tier gets its inbox and nothing
// else: no task subject, no topic subject either way, and not the topic-stream
// info grant that any profile with a topic gets. Both sides are still
// non-empty, which is what keeps the mint from reading an empty side as
// unrestricted.
func TestAProfileWithNoTopicsReachesNoTopic(t *testing.T) {
	t.Parallel()
	g, err := profileGrants(cluster, "", clusterPod, TopicGrants{})
	if err != nil {
		t.Fatalf("profileGrants: %v", err)
	}
	if len(g.Publish) == 0 || len(g.Subscribe) == 0 {
		t.Fatalf("a no-topics profile derived %d publish and %d subscribe grants; an empty side mints as unrestricted", len(g.Publish), len(g.Subscribe))
	}
	for _, s := range append(append([]string{}, g.Publish...), g.Subscribe...) {
		if strings.Contains(s, "a2a.topics") || strings.Contains(s, "TOPICS") {
			t.Errorf("a no-topics profile was granted %q", s)
		}
		if !strings.HasPrefix(s, "_INBOX."+clusterPod+".") {
			t.Errorf("a profile with no topics and no tier was granted %q; want its inbox alone", s)
		}
	}

	h := startHarness(t, profileMap, profileTokens())
	nc, violations := h.connectAs(t, clusterPod, tokenClusterPod)
	checkPublish(t, nc, violations, map[string]bool{
		"_INBOX." + clusterPod + ".r":                        false,
		lib.TaskEventsSubject(cluster, "task-3"):             true,
		"a2a.topics.shared.blueprint":                        true,
		"a2a.topics.agent.cluster-a.findings":                true,
		"$JS.API.STREAM.INFO." + lib.StreamTopicsState:       true,
		"$JS.API.DIRECT.GET." + lib.StreamTopicsState + ".>": true,
		"$JS.API.STREAM.CREATE." + lib.StreamTopicsState:     true,
		"a2a.agents." + cluster:                              true,
		"anything.at.all":                                    true,
	})
	if !subscribeRefused(t, nc, violations, "a2a.topics.>") {
		t.Error("a no-topics profile pod may subscribe to the blackboard")
	}
}

// The pod attestation is required exactly as it is for a session: the pod name
// becomes consumer names and an inbox.
func TestAProfileTokenWithoutAUsablePodIsRefusedAtConnect(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	for name, token := range map[string]string{"no pod": tokenAuditorNone, "dotted pod": tokenAuditorDots} {
		if nc, err := nats.Connect(h.url, h.dial, nats.Token(token), nats.CustomInboxPrefix("_INBOX."+auditorPod1)); err == nil {
			nc.Close()
			t.Errorf("%s: connected; a profile entry must refuse a token whose pod it cannot use", name)
		}
	}
}

func TestTheMapRefusesProfileEntriesItCannotServe(t *testing.T) {
	t.Parallel()
	entry := func(extra string) string {
		return `{"version":"v","identities":[{"serviceAccount":"` + auditorSA + `","user":"profile-auditor","account":"APP",` + extra + `}]}`
	}
	cases := map[string]string{
		"grants on a profile entry": `"narrowing":"profile","profile":"auditor","grants":{"publish":["a2a.tasks.>"],"subscribe":["_INBOX.x.>"]}`,
		"no profile":                `"narrowing":"profile","grants":{}`,
		"dotted profile":            `"narrowing":"profile","profile":"a.b","grants":{}`,
		"wildcard profile":          `"narrowing":"profile","profile":"*","grants":{}`,
		"non-topic publish grant":   `"narrowing":"profile","profile":"auditor","topics":{"publish":["tasks.x"]},"grants":{}`,
		"wildcard topic grant":      `"narrowing":"profile","profile":"auditor","topics":{"subscribe":["shared.*"]},"grants":{}`,
		"prefixed topic grant":      `"narrowing":"profile","profile":"auditor","topics":{"subscribe":["a2a.topics.shared.blueprint"]},"grants":{}`,
		"profile on a pod entry":    `"narrowing":"pod","profile":"auditor","grants":{}`,
		"topics on a static entry":  `"topics":{"publish":["shared.blueprint"]},"grants":{"publish":["x"],"subscribe":["y"]}`,
		"profile on a static entry": `"profile":"auditor","grants":{"publish":["x"],"subscribe":["y"]}`,
	}
	for name, extra := range cases {
		if _, err := ParseIdentityMap([]byte(entry(extra))); err == nil {
			t.Errorf("%s: the map parsed; want it refused", name)
		}
	}
	if _, err := ParseIdentityMap([]byte(entry(`"narrowing":"profile","profile":"auditor","topics":{"publish":["agent.auditor.findings"],"subscribe":["shared.blueprint"]},"grants":{}`))); err != nil {
		t.Errorf("a well-formed profile entry was refused: %v", err)
	}
}

// The mint repeats the topic check, so a grant set that reached profileGrants
// without passing the map cannot mint a non-topic subject.
func TestProfileGrantsRefusesANonTopicRatherThanMintingIt(t *testing.T) {
	t.Parallel()
	for _, bad := range []string{">", "a2a.tasks.>", "shared.>", "agent.x", ""} {
		if _, err := profileGrants(auditor, "", auditorPod1, TopicGrants{Subscribe: []string{bad}}); err == nil {
			t.Errorf("profileGrants accepted topic %q", bad)
		}
		if _, err := profileGrants(auditor, "", auditorPod1, TopicGrants{Publish: []string{bad}}); err == nil {
			t.Errorf("profileGrants accepted publish topic %q", bad)
		}
	}
}

// The stage-prop dispatcher of the hand-off test below: a static principal
// that sends the offer and the confirm on a pod's dispatch subject and reads
// the pod's accept and its renewals.
const (
	itestDispatcherSA    = "system:serviceaccount:kubeagents-system:agent-a2a-dispatcher"
	itestDispatcherUser  = "itest-dispatcher"
	itestDispatcherToken = "token-for-the-dispatcher-serviceaccount-padded-to-a-real-length"
	itestDispatcherEntry = `"identities": [
    {
      "serviceAccount": "` + itestDispatcherSA + `",
      "user": "` + itestDispatcherUser + `",
      "account": "APP",
      "grants": {
        "publish": ["a2a.dispatch.>", "_INBOX.` + itestDispatcherUser + `.>"],
        "subscribe": ["a2a.dispatch.>", "_INBOX.` + itestDispatcherUser + `.>"]
      }
    },`
)

// The real profile worker runs a whole task under nothing but the grants the
// profile narrowing mints: the hand-off and the lease on its pod connection,
// and the task's events and input on the task connection that the confirm's
// task credential opens. It is the profile-shape counterpart of
// TestASessionAdapterRunsAWholeTaskUnderItsOwnGrants, and the check that the
// enumerations in profileGrants and profileTaskGrants are what the worker
// actually asks for.
func TestAProfileWorkerRunsAWholeTaskUnderItsOwnGrants(t *testing.T) {
	t.Parallel()
	kp, pub := taskSigningKey(t)
	tokens := profileTokens()
	tokens[itestDispatcherToken] = Attested{ServiceAccount: itestDispatcherSA}
	h := startHarness(t, strings.Replace(profileMap, `"identities": [`, itestDispatcherEntry, 1), tokens, withTaskSigningKeys(pub))
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()

	provisionTasksStream(t, h)

	const taskID = "task-profile-1"
	disp, _ := h.connectAs(t, itestDispatcherUser, itestDispatcherToken)
	accepts, err := disp.SubscribeSync(lib.DispatchAcceptSubject(auditor, "read", auditorPod1))
	if err != nil {
		t.Fatal(err)
	}
	renewals, err := disp.SubscribeSync(lib.DispatchLeaseSubject(auditor, "read", auditorPod1))
	if err != nil {
		t.Fatal(err)
	}

	// The worker's log: both of its connections report a refusal of the bus
	// there, and nowhere else.
	logs := &safeBuffer{}
	done := make(chan error, 1)
	go func() {
		done <- workeradapter.RunProfileWorker(ctx, workeradapter.Config{
			Driver:          stubCoreAgentDriver(),
			NATSURL:         h.url,
			BusTokenFile:    tokenFile(t, tokenAuditorPod1),
			PodName:         auditorPod1,
			Profile:         auditor,
			ProfileExecutor: true,
			// The stub reads the opening prompt before answering: one that exits
			// first fails the adapter's stdin write and the task ends spawn-failed.
			HarnessCommand: harnessStub(t, `
read first || exit 1
echo '{"type":"result","text":"audited"}'
`),
			HarnessEnv: os.Environ(),
			KillGrace:  time.Second,
			Logger:     slog.New(slog.NewTextHandler(logs, nil)),
		}, workeradapter.ProfileWorkerConfig{Tier: "read", OneShot: true})
	}()

	payload, err := json.Marshal(lib.Message{
		Role: "user", Parts: []lib.Part{{Kind: "text", Text: "audit the thing"}},
		MessageID: "msg-" + taskID, TaskID: taskID, ContextID: "ctx-" + taskID,
	})
	if err != nil {
		t.Fatal(err)
	}
	env, err := lib.NewMessageEnvelope(
		lib.Party{Session: "gateway", AgentType: "a2a-gateway"},
		taskID, "ctx-"+taskID, "corr-"+taskID, payload, lib.WithTo(lib.Party{Session: auditor}))
	if err != nil {
		t.Fatal(err)
	}
	rawEnv, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	send := func(m lib.DispatchMessage) {
		t.Helper()
		data, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		if err := disp.Publish(lib.DispatchSubject(auditor, "read", auditorPod1), data); err != nil {
			t.Fatal(err)
		}
	}
	// The worker has no readiness port here, so the offer is sent again
	// until the worker, once subscribed, accepts it.
	offer := lib.DispatchMessage{Type: lib.DispatchOffer, TaskID: taskID, Kind: lib.SubmitKindTop, Envelope: rawEnv,
		Deadline: time.Now().Add(40 * time.Second), LeaseSeconds: 30, RenewSeconds: 5, AcceptSeconds: 10}
	var accepted bool
	for !accepted && ctx.Err() == nil {
		send(offer)
		msg, err := accepts.NextMsg(500 * time.Millisecond)
		if err != nil {
			continue
		}
		var a lib.DispatchAccept
		if err := json.Unmarshal(msg.Data, &a); err != nil {
			t.Fatalf("the worker's answer does not parse: %v", err)
		}
		if a.TaskID != taskID || !a.Accepted {
			t.Fatalf("the worker answered %+v, want the offer accepted", a)
		}
		accepted = true
	}
	if !accepted {
		t.Fatal("the worker never accepted the offer on its pod connection")
	}
	send(lib.DispatchMessage{Type: lib.DispatchConfirm, TaskID: taskID,
		TaskCredential: taskToken(t, kp, func(c *taskcred.Claims) { c.Task = taskID })})

	// The final renewal goes out on the pod connection after the terminal
	// went out on the task connection.
	var final bool
	for !final {
		msg, err := renewals.NextMsgWithContext(ctx)
		if err != nil {
			t.Fatalf("no final renewal from the worker: %v", err)
		}
		var r lib.LeaseRenewal
		if err := json.Unmarshal(msg.Data, &r); err != nil {
			t.Fatalf("a renewal does not parse: %v", err)
		}
		if r.TaskID != taskID {
			t.Fatalf("a renewal for task %q, want %q", r.TaskID, taskID)
		}
		final = r.Final
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("the worker ended with an error after its one task: %v", err)
		}
	case <-ctx.Done():
		t.Fatal("the one-shot worker did not end after its task")
	}

	var sawFinal bool
	for _, e := range readEvents(t, h, auditor, taskID) {
		if e.Kind != lib.KindStatusUpdate {
			continue
		}
		var s lib.StatusUpdate
		if err := json.Unmarshal(e.Payload, &s); err != nil || !s.Final {
			continue
		}
		sawFinal = true
		if s.Status.State != lib.StateCompleted {
			t.Errorf("terminal state = %q, want completed", s.Status.State)
		}
	}
	if !sawFinal {
		t.Error("no final status event on the profile's subject")
	}
	if strings.Contains(logs.String(), "the bus refused this session") {
		t.Errorf("the bus refused something the worker asked for on its pod connection or its task connection:\n%s", logs.String())
	}
	stem := taskcred.ConsumerStem(auditorPod1, taskID)
	for _, n := range consumerNames(t, h) {
		if !strings.HasPrefix(n, stem+"-") && n != testReaderName {
			t.Errorf("consumer %q is not named for the task; a profile worker created something outside its naming contract", n)
		}
	}
}

// A profile pod that also carries a session name is refused at startup: the
// two shapes publish as different addressees.
func TestAnAdapterRefusesAProfileExecutorWithASession(t *testing.T) {
	t.Parallel()
	h := startHarness(t, profileMap, profileTokens())
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	_, err := workeradapter.Run(ctx, workeradapter.Config{
		Driver:          stubCoreAgentDriver(),
		NATSURL:         h.url,
		BusTokenFile:    tokenFile(t, tokenAuditorPod1),
		PodName:         auditorPod1,
		TaskID:          "task-profile-2",
		Profile:         auditor,
		Session:         auditorPod1,
		ProfileExecutor: true,
		HarnessCommand:  harnessStub(t, `echo '{"type":"result","text":"x"}'`),
		HarnessEnv:      os.Environ(),
		TaskDeadline:    10 * time.Second,
	})
	if err == nil || !strings.Contains(err.Error(), lib.EnvProfileExecutor) {
		t.Fatalf("want a startup refusal naming %s, got %v", lib.EnvProfileExecutor, err)
	}
}

// A narrowed pod named after a mapped principal would be granted that
// principal's inbox, since the user and the inbox prefix are the pod name. The
// callout refuses it at connect.
func TestANarrowedPodNamedAfterAMappedPrincipalIsRefused(t *testing.T) {
	t.Parallel()
	const tokenPodNamedLikeAnEntry = "token-for-an-auditor-pod-named-like-a-mapped-user-padded-ok"
	tokens := profileTokens()
	tokens[tokenPodNamedLikeAnEntry] = Attested{ServiceAccount: auditorSA, PodName: "profile-cluster-a", PodUID: "uid-x"}
	h := startHarness(t, profileMap, tokens)
	if nc, err := nats.Connect(h.url, h.dial, nats.Token(tokenPodNamedLikeAnEntry), nats.CustomInboxPrefix("_INBOX.profile-cluster-a")); err == nil {
		nc.Close()
		t.Fatal("a pod named after a mapped principal connected; it would hold that principal's inbox")
	}
}

// A profile that only publishes still opens the topic streams: `a2a topics
// write` resolves through TopicRegistry before it publishes.
func TestAPublishOnlyProfileCanResolveItsTopic(t *testing.T) {
	t.Parallel()
	g, err := profileGrants(auditor, "", auditorPod1, TopicGrants{Publish: []string{auditorPublishTopic}})
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"$JS.API.STREAM.INFO." + lib.StreamTopicsState, "$JS.API.STREAM.INFO." + lib.StreamTopicsJournal, "a2a.topics." + auditorPublishTopic} {
		if !containsString(g.Publish, want) {
			t.Errorf("a publish-only profile lacks %s", want)
		}
	}
}

// An agent-scoped topic has one writer, the agent it names. A profile may read
// another agent's topic but not publish on it, refused at parse and at mint.
func TestAProfileMayNotPublishAnotherAgentsTopic(t *testing.T) {
	t.Parallel()
	if _, err := profileGrants(auditor, "", auditorPod1, TopicGrants{Publish: []string{"agent.platform.upgrade-readiness"}}); err == nil {
		t.Error("profileGrants minted a publish on the platform agent's topic for the auditor profile")
	}
	if _, err := profileGrants(auditor, "", auditorPod1, TopicGrants{Subscribe: []string{"agent.platform.upgrade-readiness"}, Publish: []string{"shared.blueprint", auditorPublishTopic}}); err != nil {
		t.Errorf("reading another agent's topic or publishing a shared or own topic was refused: %v", err)
	}
	raw := `{"version":"v","identities":[{"serviceAccount":"` + auditorSA + `","user":"profile-auditor","account":"APP","narrowing":"profile","profile":"auditor","topics":{"publish":["agent.platform.upgrade-readiness"]},"grants":{}}]}`
	if _, err := ParseIdentityMap([]byte(raw)); err == nil {
		t.Error("the map parsed a profile entry publishing another agent's topic")
	}
}

// A session-ServiceAccount pod named after a profile would be minted that
// profile's events and input, since a session's subjects are its pod name. The
// callout refuses it at connect; a real session name still connects.
func TestASessionPodNamedAfterAProfileIsRefused(t *testing.T) {
	t.Parallel()
	const tokenSessionNamedAuditor = "token-for-a-session-sa-pod-named-like-the-auditor-profile-pad"
	tokens := profileTokens()
	tokens[tokenSessionNamedAuditor] = Attested{ServiceAccount: sessionSA, PodName: auditor, PodUID: "uid-s"}
	h := startHarness(t, profileMap, tokens)
	if nc, err := nats.Connect(h.url, h.dial, nats.Token(tokenSessionNamedAuditor), nats.CustomInboxPrefix("_INBOX."+auditor)); err == nil {
		nc.Close()
		t.Fatal("a session pod named after the auditor profile connected; it would hold the profile's task plane")
	}
	nc, violations := h.connectAs(t, podA, tokenPodA)
	checkPublish(t, nc, violations, map[string]bool{lib.TaskEventsSubject(podA, "t"): false})
}

// The refusal for a pod named after a profile says what it would have been
// handed: a profile is an addressee, so it is the profile's task subjects, not
// an inbox. Asserted in-process, since the client sees only "Authorization
// Violation".
func TestTheRefusalForAPodNamedAfterAProfileNamesItsTaskSubjects(t *testing.T) {
	t.Parallel()
	const tokenSessionNamedAuditor = "token-for-a-session-sa-pod-named-like-the-auditor-profile-pad"
	tokens := profileTokens()
	tokens[tokenSessionNamedAuditor] = Attested{ServiceAccount: sessionSA, PodName: auditor, PodUID: "uid-s"}
	svc := newReservedTestService(t, profileMap, tokens, renderedFixtureAuthUsers(t))
	_, err := authorizeAddresseeToken(svc, tokenSessionNamedAuditor)
	if err == nil {
		t.Fatal("a session pod named after the auditor profile was authorized")
	}
	for _, want := range []string{string(reservedProfile), "its task subjects are that addressee's"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("refusal %q lacks %q", err, want)
		}
	}
}

// natsMatch reports whether a grant pattern covers a subject, by NATS's token
// rules: "*" is one token, ">" one or more at the end.
func natsMatch(pattern, subject string) bool {
	p, s := strings.Split(pattern, "."), strings.Split(subject, ".")
	for i, tok := range p {
		if tok == ">" {
			return len(s) > i
		}
		if i >= len(s) || (tok != "*" && tok != s[i]) {
			return false
		}
	}
	return len(p) == len(s)
}

func grantsCover(patterns []string, subject string) bool {
	for _, p := range patterns {
		if natsMatch(p, subject) {
			return true
		}
	}
	return false
}

// A worker's dispatch and lease grants are its own (profile, tier, pod)'s:
// they cover none of another tier's, another pod's or another profile's
// subjects. (The task subjects carry no tier, so .in and .events can't be
// scoped by it: #3889.) An entry with no tier gets no dispatch or lease grant.
func TestAWorkersDispatchAndLeaseGrantsAreItsOwn(t *testing.T) {
	t.Parallel()
	g, err := profileGrants(auditor, "read", auditorPod1, TopicGrants{})
	if err != nil {
		t.Fatal(err)
	}
	own := map[string]bool{
		lib.DispatchAcceptSubject(auditor, "read", auditorPod1): true,
		lib.DispatchLeaseSubject(auditor, "read", auditorPod1):  true,
	}
	for subject := range own {
		if !grantsCover(g.Publish, subject) {
			t.Errorf("publish %s is not granted; it's the worker's own", subject)
		}
	}
	if !grantsCover(g.Subscribe, lib.DispatchSubject(auditor, "read", auditorPod1)) {
		t.Error("the worker's own dispatch subject is not granted")
	}
	for _, other := range []struct{ profile, tier, pod string }{
		{auditor, "unattended", auditorPod1},
		{auditor, "read", auditorPod2},
		{cluster, "read", auditorPod1},
	} {
		for _, subject := range []string{
			lib.DispatchAcceptSubject(other.profile, other.tier, other.pod),
			lib.DispatchLeaseSubject(other.profile, other.tier, other.pod),
		} {
			if grantsCover(g.Publish, subject) {
				t.Errorf("publish %s is granted to %s/read/%s", subject, auditor, auditorPod1)
			}
		}
		if grantsCover(g.Subscribe, lib.DispatchSubject(other.profile, other.tier, other.pod)) {
			t.Errorf("subscribe %s is granted to %s/read/%s", lib.DispatchSubject(other.profile, other.tier, other.pod), auditor, auditorPod1)
		}
	}
	// No grant on the lease bucket at all: a worker never writes it.
	for _, p := range append(append([]string{}, g.Publish...), g.Subscribe...) {
		if strings.Contains(p, lib.ProfileLeaseBucket) {
			t.Errorf("a grant on the lease bucket: %s", p)
		}
	}

	tierless, err := profileGrants(auditor, "", auditorPod1, TopicGrants{})
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range append(append([]string{}, tierless.Publish...), tierless.Subscribe...) {
		if strings.HasPrefix(p, "a2a.dispatch.") || strings.Contains(p, lib.ProfileLeaseBucket) {
			t.Errorf("an entry with no tier is granted %s", p)
		}
	}
}

// A tier is a profile entry's alone, and one of the profile tiers.
func TestAProfileEntrysTierIsCheckedAtParse(t *testing.T) {
	t.Parallel()
	for name, entry := range map[string]string{
		"an unknown tier":          `{"serviceAccount":"system:serviceaccount:ns:p","user":"profile-p","account":"APP","narrowing":"profile","profile":"p","tier":"admin","grants":{"publish":[],"subscribe":[]}}`,
		"a tier on a static entry": `{"serviceAccount":"system:serviceaccount:ns:s","user":"s","account":"APP","tier":"read","grants":{"publish":["x"],"subscribe":["y"]}}`,
	} {
		if _, err := ParseIdentityMap([]byte(`{"version":"v","identities":[` + entry + `]}`)); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
	for _, tier := range []string{"", "read", "unattended"} {
		entry := `{"serviceAccount":"system:serviceaccount:ns:p","user":"profile-p","account":"APP","narrowing":"profile","profile":"p","tier":"` + tier + `","grants":{"publish":[],"subscribe":[]}}`
		if _, err := ParseIdentityMap([]byte(`{"version":"v","identities":[` + entry + `]}`)); err != nil {
			t.Errorf("tier %q was refused: %v", tier, err)
		}
	}
}
