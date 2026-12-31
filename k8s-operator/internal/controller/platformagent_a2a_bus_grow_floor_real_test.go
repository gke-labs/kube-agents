package controller

import (
	"context"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"github.com/gke-labs/kube-agents/k8s-operator/internal/bustest"
)

// The one-to-three floor against three real nats-servers of the binary
// A2A_BUS_NATS_SERVER_BIN names. A server before 2.12.8 can crash when a
// stream just restored is raised to three replicas (nats-server
// 44b6d0b730), so the operator reads every server's own /varz before a grow
// starts. Here it reads real ones, with the operator's decoder, HTTP client
// and server-name check: below the floor the refusal names the version each
// server reports, and the start is held; at or above it the grow starts. The
// bus version workflow runs this on every hop, in place of the one-to-three
// restore tests on a hop below the floor. Like the walk gate's real-server
// test, it has no embedded form.
func TestTheGrowFloorReadsRealServersAtTheirVersion(t *testing.T) {
	bin := bustest.Binary(t)
	if bin == "" {
		if os.Getenv(realServerRequiredEnv) != "" {
			t.Fatalf("%s is set but %s is unset: this test has no embedded form, so it would skip", realServerRequiredEnv, bustest.BinEnv)
		}
		t.Skipf("%s is unset: the one-to-three floor's real-server read needs a nats-server binary (hack/nats-server-bin.sh fetches the pinned one)", bustest.BinEnv)
	}
	version, ok := parseA2ABusServerVersion(os.Getenv(bustest.VersionEnv))
	if !ok {
		t.Fatalf("%s=%q is not a server version", bustest.VersionEnv, os.Getenv(bustest.VersionEnv))
	}
	below := version.Less(a2aBusGrowFloor)

	ports := bustest.FreePorts(t, 3)
	routes := make([]string, 0, len(ports))
	for _, p := range ports {
		routes = append(routes, "nats://127.0.0.1:"+strconv.Itoa(p))
	}
	monitor := map[string]string{}
	var servers []*bustest.Process
	for i, port := range ports {
		name := "test-agent-a2a-nats-" + strconv.Itoa(i)
		s := bustest.Start(t, bustest.Options{
			Name: name, StoreDir: t.TempDir(),
			ClusterName: "bus-" + strconv.Itoa(ports[0]), ClusterPort: port, Routes: routes,
		})
		p, ok := s.(*bustest.Process)
		if !ok {
			t.Fatalf("%s started embedded with %s set", name, bustest.BinEnv)
		}
		monitor[name] = p.MonitorURL()
		servers = append(servers, p)
	}
	formDeadline := time.Now().Add(a2aClusterFormDeadline)
	for {
		peered, leaders := 0, 0
		for _, s := range servers {
			if realBusPeerCount(s) >= len(servers)-1 {
				peered++
			}
			if s.JetStreamIsLeader() {
				leaders++
			}
		}
		if peered == len(servers) && leaders == 1 {
			break
		}
		if time.Now().After(formDeadline) {
			for _, s := range servers {
				t.Logf("%s: peers %d, meta leader %v\n%s", s.Name(), realBusPeerCount(s), s.JetStreamIsLeader(), s.LogTail())
			}
			t.Fatalf("the three servers did not form a JetStream cluster with one meta leader within %s", a2aClusterFormDeadline)
		}
		time.Sleep(realBusPollInterval)
	}
	realVarz := func(ctx context.Context, _ *agentv1alpha1.PlatformAgent, pod *corev1.Pod) (a2aBusVarz, error) {
		return a2aBusReadVarzAt(ctx, monitor[pod.Name]+a2aBusVarzPath, pod.Name)
	}

	// The read of all three, as the floor takes it.
	three := growFloorRig(t, 3, 3, "")
	three.poller.r.busVarz = realVarz
	srv := three.poller.r.readA2ABusServers(context.Background(), three.agent(), three.sts())
	if !srv.known || srv.oldest != version || srv.newest != version {
		t.Fatalf("read %+v; want every server answering at %s", srv.running, version)
	}
	refusal := a2aBusGrowRefusal(srv)
	if below {
		want := "test-agent-a2a-nats-0, test-agent-a2a-nats-1, test-agent-a2a-nats-2 run NATS server " + version.String()
		if !strings.Contains(refusal, want) {
			t.Fatalf("refusal at %s = %q, want it to contain %q", version, refusal, want)
		}
	} else if refusal != "" {
		t.Fatalf("refusal at %s = %q, want none at or above %s", version, refusal, a2aBusGrowFloor)
	}

	// The start itself: a one-server bus asked for three, its server the
	// first real one.
	one := growFloorRig(t, 1, 3, "")
	one.poller.r.busVarz = realVarz
	agent, held := one.resolve()
	if below {
		if agent.Status.BusMigration != nil {
			t.Fatalf("a one-to-three run started on NATS server %s: %+v", version, agent.Status.BusMigration)
		}
		for _, want := range []string{"test-agent-a2a-nats-0 runs NATS server " + version.String(), "before " + a2aBusGrowFloor.String() + " can crash"} {
			if !strings.Contains(held, want) {
				t.Errorf("hold at %s = %q, want it to contain %q", version, held, want)
			}
		}
		return
	}
	if held != "" {
		t.Fatalf("held at %s: %q", version, held)
	}
	if run := agent.Status.BusMigration; run == nil || busMigrationLeg(run.Leg) != busMigrationGrow {
		t.Fatalf("no one-to-three run started on NATS server %s: %+v", version, run)
	}
}
