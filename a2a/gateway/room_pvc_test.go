package gateway

import (
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sfake "k8s.io/client-go/kubernetes/fake"
)

func TestRoomKeyForConversation(t *testing.T) {
	cases := []struct {
		conv   string
		want   string
		wantOK bool
	}{
		{"slack:C01OPS001/1700000000.000100", "slack:C01OPS001", true},
		{"slack:C01OPS001/1700000000.000200", "slack:C01OPS001", true},
		{"slack:dm/D01JUSTIN/1700000000.000100", "slack:dm/D01JUSTIN", true},
		{"slack:dm/D01JUSTIN", "slack:dm/D01JUSTIN", true},
		{"gchat:spaces/AAA/threads/BBB", "gchat:spaces/AAA", true},
		{"teams:19:abc@thread.tacv2;messageid=123", "teams:19:abc@thread.tacv2", true},
		{"discord:g1/c1", "", false},
		{"a2a:caller:ctx", "", false},
		{"console:tok", "", false},
		{"trigger:id", "", false},
		{"inject:k", "", false},
	}
	for _, tc := range cases {
		got, ok := roomKeyForConversation(tc.conv)
		if got != tc.want || ok != tc.wantOK {
			t.Errorf("roomKeyForConversation(%q) = (%q, %v), want (%q, %v)", tc.conv, got, ok, tc.want, tc.wantOK)
		}
	}
}

func TestFromEnvRoomPVCSizeValidation(t *testing.T) {
	setBaseGatewayEnv := func(t *testing.T) {
		t.Helper()
		t.Setenv("SLACK_BOT_TOKEN", "xoxb-test")
		t.Setenv("SLACK_APP_TOKEN", "xapp-test")
		t.Setenv("NATS_URL", "nats://bus:4222")
		t.Setenv("SESSION_KV_SALT", "test-salt")
		t.Setenv("A2A_GATEWAY_SIGNING_KEY", "test-key")
		t.Setenv("A2A_SPAWN_SESSIONS", "false")
	}

	setBaseGatewayEnv(t)
	t.Setenv(envRoomPVCSize, "1Gi")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatalf("FromEnv(1Gi): %v", err)
	}
	if cfg.RoomPVCSize != "1Gi" {
		t.Fatalf("RoomPVCSize = %q, want 1Gi", cfg.RoomPVCSize)
	}

	for _, bad := range []string{"0", "-1Gi", "not-a-size"} {
		setBaseGatewayEnv(t)
		t.Setenv(envRoomPVCSize, bad)
		if _, err := FromEnv(); err == nil {
			t.Errorf("FromEnv(%q) succeeded, want error", bad)
		}
	}
}

func TestSpawnCreatesAndMountsPerRoomPVC(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{
		Namespace:             "test-ns",
		WorkerImage:           "img",
		SessionServiceAccount: "agent-a2a-session",
		TaskDeadline:          15 * time.Minute,
		NATSURL:               "nats://bus:4222",
		RoomPVCSize:           "1Gi",
	}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	rec1 := &SessionRecord{Key: "slack:C01OPS001/1700.1", ContextID: "ctx-1", BusSession: "chat-room-1", Addressee: "chat-room-1"}
	rec2 := &SessionRecord{Key: "slack:C01OPS001/1700.2", ContextID: "ctx-2", BusSession: "chat-room-2", Addressee: "chat-room-2"}
	if _, err := s.Spawn(context.Background(), rec1, "task-1", "", 1); err != nil {
		t.Fatalf("Spawn(rec1): %v", err)
	}
	if _, err := s.Spawn(context.Background(), rec2, "task-2", "", 1); err != nil {
		t.Fatalf("Spawn(rec2): %v", err)
	}

	pvcs, err := cs.CoreV1().PersistentVolumeClaims("test-ns").List(context.Background(), metav1.ListOptions{})
	if err != nil {
		t.Fatalf("list PVCs: %v", err)
	}
	if len(pvcs.Items) != 1 {
		t.Fatalf("got %d PVCs for two threads in the same room, want 1", len(pvcs.Items))
	}
	wantPVC := roomPVCName("agent", "slack:C01OPS001")
	pvc := pvcs.Items[0]
	if pvc.Name != wantPVC {
		t.Fatalf("PVC name = %q, want %q", pvc.Name, wantPVC)
	}
	if got := pvc.Spec.Resources.Requests[corev1.ResourceStorage]; got.Cmp(resource.MustParse("1Gi")) != 0 {
		t.Fatalf("PVC storage = %s, want 1Gi", got.String())
	}

	pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-room-1", metav1.GetOptions{})
	if err != nil {
		t.Fatalf("get pod: %v", err)
	}
	if pod.Spec.SecurityContext == nil || pod.Spec.SecurityContext.FSGroup == nil || *pod.Spec.SecurityContext.FSGroup != workerRunAsUser {
		t.Fatalf("FSGroup = %v, want %d", pod.Spec.SecurityContext, workerRunAsUser)
	}
	var hasRoomMount, hasRoomEnv, hasHomeEnv bool
	for _, m := range pod.Spec.Containers[0].VolumeMounts {
		if m.Name == roomVolumeName && m.MountPath == roomMountPath {
			hasRoomMount = true
		}
	}
	for _, e := range pod.Spec.Containers[0].Env {
		if e.Name == envRoomDir && e.Value == roomMountPath {
			hasRoomEnv = true
		}
		if e.Name == "HOME" {
			hasHomeEnv = true
		}
	}
	if !hasRoomMount || !hasRoomEnv || hasHomeEnv {
		t.Fatalf("pod room wiring unexpected: mount=%v env=%v homeEnv=%v", hasRoomMount, hasRoomEnv, hasHomeEnv)
	}

	// Warm pods have no room yet and must not attach a room PVC.
	if err := s.SpawnWarm(context.Background(), "chat-warm-1"); err != nil {
		t.Fatalf("SpawnWarm: %v", err)
	}
	warmPod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), "chat-warm-1", metav1.GetOptions{})
	if err != nil {
		t.Fatalf("get warm pod: %v", err)
	}
	for _, v := range warmPod.Spec.Volumes {
		if v.Name == roomVolumeName {
			t.Fatalf("warm pod unexpectedly mounted room volume")
		}
	}
}

func TestWarmPoolDisabledWithRoomPVC(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := Config{
		Namespace:             "test-ns",
		WorkerImage:           "img",
		SessionServiceAccount: "agent-a2a-session",
		TaskDeadline:          15 * time.Minute,
		DefaultAddressee:      RouteSession,
		SessionReuse:          true,
		WarmSessions:          1,
		MaxSessions:           4,
	}
	spawner := &podSpawner{cfg: &cfg, client: cs, log: slog.Default()}
	gw := &Gateway{cfg: &cfg, spawner: spawner}
	rec := &SessionRecord{Key: "slack:C01OPS001/1700.1", Profile: sessionProfile, SessionRouted: true}

	if !gw.warmPoolOn() {
		t.Fatalf("warmPoolOn() = false without RoomPVCSize, want true")
	}
	if !warmClaimEligible(&cfg, rec) {
		t.Fatalf("warmClaimEligible() = false without RoomPVCSize, want true")
	}

	cfg.RoomPVCSize = "1Gi"
	gw.cfg = &cfg
	if gw.warmPoolOn() {
		t.Fatalf("warmPoolOn() = true with RoomPVCSize set, want false")
	}
	if warmClaimEligible(&cfg, rec) {
		t.Fatalf("warmClaimEligible() = true with RoomPVCSize set, want false")
	}
}

func TestAgentNameForConfigAndRoomPVCName(t *testing.T) {
	if got := agentNameForConfig(&Config{OwnerDeployment: "alpha-a2a-gateway", SessionServiceAccount: "beta-a2a-session"}); got != "alpha" {
		t.Fatalf("agentNameForConfig(OwnerDeployment) = %q, want alpha", got)
	}
	if got := agentNameForConfig(&Config{SessionServiceAccount: "beta-a2a-session"}); got != "beta" {
		t.Fatalf("agentNameForConfig(SessionServiceAccount) = %q, want beta", got)
	}
	if got := agentNameForConfig(&Config{}); got != "" {
		t.Fatalf("agentNameForConfig(empty) = %q, want empty", got)
	}
	if got := roomPVCName("alpha", "slack:C01OPS001"); !strings.HasPrefix(got, "alpha-room-") {
		t.Fatalf("roomPVCName(alpha, ...) = %q, want prefix alpha-room-", got)
	}
}

func TestSpawnSkipsRoomPVCForNonRoomSurfaces(t *testing.T) {
	cs := k8sfake.NewSimpleClientset()
	cfg := &Config{
		Namespace:             "test-ns",
		WorkerImage:           "img",
		SessionServiceAccount: "agent-a2a-session",
		TaskDeadline:          15 * time.Minute,
		NATSURL:               "nats://bus:4222",
		RoomPVCSize:           "1Gi",
	}
	s := &podSpawner{cfg: cfg, client: cs, log: slog.Default()}

	for i, key := range []string{"a2a:caller:ctx", "console:tok", "trigger:id", "inject:k"} {
		podName := "non-room-" + string(rune('a'+i))
		rec := &SessionRecord{Key: key, ContextID: "ctx", BusSession: podName, Addressee: podName}
		if _, err := s.Spawn(context.Background(), rec, "task-1", "", 1); err != nil {
			t.Fatalf("Spawn(%q): %v", key, err)
		}
		pod, err := cs.CoreV1().Pods("test-ns").Get(context.Background(), podName, metav1.GetOptions{})
		if err != nil {
			t.Fatalf("get pod %q: %v", podName, err)
		}
		for _, v := range pod.Spec.Volumes {
			if v.Name == roomVolumeName {
				t.Fatalf("pod for %q unexpectedly mounted room volume", key)
			}
		}
		for _, e := range pod.Spec.Containers[0].Env {
			if e.Name == envRoomDir {
				t.Fatalf("pod for %q unexpectedly set %s", key, envRoomDir)
			}
		}
	}
	pvcs, err := cs.CoreV1().PersistentVolumeClaims("test-ns").List(context.Background(), metav1.ListOptions{})
	if err != nil {
		t.Fatalf("list PVCs: %v", err)
	}
	if len(pvcs.Items) != 0 {
		t.Fatalf("got %d PVCs for non-room surfaces, want 0", len(pvcs.Items))
	}
}
