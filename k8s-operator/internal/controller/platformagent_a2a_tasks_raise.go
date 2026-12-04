package controller

import (
	"context"
	"fmt"
	"strconv"
	"strings"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// tasksRaiseMinMajor and tasksRaiseMinMinor are the first nats-server
// release that applies a max_consumers change to a live stream (#8095).
// Earlier servers refuse the update, so below it a narrow TASKS is left as
// it is and the session cap stays fitted (sessionCapRemedy).
const (
	tasksRaiseMinMajor = 2
	tasksRaiseMinMinor = 12
)

// natsVersionAtLeast reports whether v, a nats-server version as /varz
// reports it ("2.12.1", "v2.12.0", "2.12.0-RC.1"), is major.minor or later.
// A pre-release of major.minor.0 is earlier than major.minor.0 and doesn't
// count. A version that doesn't parse doesn't count either: the gate only
// opens on a version it can read.
func natsVersionAtLeast(v string, major, minor int) bool {
	v = strings.TrimPrefix(strings.TrimSpace(v), "v")
	core, pre, _ := strings.Cut(v, "-")
	core, _, _ = strings.Cut(core, "+")
	parts := strings.Split(core, ".")
	if len(parts) != 3 {
		return false
	}
	nums := make([]int, 3)
	for i, p := range parts {
		n, err := strconv.Atoi(p)
		if err != nil || n < 0 {
			return false
		}
		nums[i] = n
	}
	switch {
	case nums[0] != major:
		return nums[0] > major
	case nums[1] != minor:
		return nums[1] > minor
	default:
		return pre == "" || nums[2] > 0
	}
}

// tasksRaiseInputs is what the TASKS raise gate judges.
type tasksRaiseInputs struct {
	// settled is busSettled's verdict on the bus StatefulSet.
	settled bool
	// run is status.busMigration.
	run *agentv1alpha1.BusMigrationStatus
	// servers is the bus's server count.
	servers int
	// versions is each server's /varz version by ordinal. A server that
	// gave no usable answer has no entry.
	versions map[int]string
}

// tasksRaiseVerdict reports whether TASKS's max_consumers may be raised in
// place, and if not, why. Every server has to report 2.12 or later: in a
// cluster the update goes through the stream's leader, and a server below
// 2.12 that becomes leader later would hold a config it can't apply. The bus
// has to be at rest (no roll, no conversion), and no bus migration may be in
// flight or failed and waiting for a person, since a run owns TASKS until it
// ends.
func tasksRaiseVerdict(in tasksRaiseInputs) (bool, string) {
	if run := in.run; run != nil {
		phase := busMigrationPhase(run.Phase)
		if !busMigrationTerminal(phase) {
			return false, "a bus migration is under way"
		}
		if phase == busMigrationFailed && !run.GivenUp {
			return false, "the last bus migration failed and waits for a person"
		}
	}
	if !in.settled {
		return false, "the bus is not at rest (rolling, converting or not ready)"
	}
	if in.servers < 1 {
		return false, "the bus has no servers"
	}
	var below, unread []string
	for ordinal := 0; ordinal < in.servers; ordinal++ {
		v, ok := in.versions[ordinal]
		switch {
		case !ok || v == "":
			unread = append(unread, strconv.Itoa(ordinal))
		case !natsVersionAtLeast(v, tasksRaiseMinMajor, tasksRaiseMinMinor):
			below = append(below, fmt.Sprintf("%d (%s)", ordinal, v))
		}
	}
	if len(unread) > 0 {
		return false, "no version read from server " + strings.Join(unread, ", ")
	}
	if len(below) > 0 {
		return false, fmt.Sprintf("server %s runs below nats-server %d.%d", strings.Join(below, ", "), tasksRaiseMinMajor, tasksRaiseMinMinor)
	}
	return true, ""
}

// tasksRaiseGate reads what tasksRaiseVerdict judges: the bus StatefulSet,
// status.busMigration, and each server's /varz version by ordinal. A server
// counts only when its pod is the StatefulSet's (by UID), on its current
// revision and not being deleted, as scrapeServers counts them. a2aBusVarz
// checks that the answer is that server's own.
func (r *PlatformAgentReconciler) tasksRaiseGate(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (bool, string, error) {
	sts, settled, err := r.busStatefulSetSettled(ctx, agent)
	if err != nil {
		return false, "", err
	}
	in := tasksRaiseInputs{settled: settled, run: agent.Status.BusMigration, versions: map[int]string{}}
	if sts == nil {
		open, why := tasksRaiseVerdict(in)
		return open, why, nil
	}
	in.servers = int(busServers(sts))
	if !settled || in.run != nil && !busMigrationTerminal(busMigrationPhase(in.run.Phase)) {
		open, why := tasksRaiseVerdict(in)
		return open, why, nil
	}
	for ordinal := 0; ordinal < in.servers; ordinal++ {
		pod := &corev1.Pod{}
		name := fmt.Sprintf("%s-%d", sts.Name, ordinal)
		if err := r.podReader().Get(ctx, types.NamespacedName{Namespace: sts.Namespace, Name: name}, pod); err != nil {
			if apierrors.IsNotFound(err) {
				continue
			}
			return false, "", err
		}
		if owner := metav1.GetControllerOf(pod); owner == nil || owner.UID != sts.UID {
			continue
		}
		if pod.Labels[appsv1.ControllerRevisionHashLabelKey] != sts.Status.UpdateRevision || pod.DeletionTimestamp != nil {
			continue
		}
		varz, err := r.a2aBusVarz(ctx, agent, pod)
		if err != nil {
			continue
		}
		in.versions[ordinal] = varz.Version
	}
	open, why := tasksRaiseVerdict(in)
	return open, why, nil
}

// busStatefulSetSettled reads the bus StatefulSet and reports whether it is
// at rest: the controller has seen its spec, every replica is updated and
// ready on one revision, and it runs the server count the CR resolves to (not
// mid-conversion). Only a StatefulSet this CR controls counts; any other, or
// none, is (nil, false). A method, read through a2aReader, so the walk over
// pod-bearing builders (TestTheWalkCallsEveryPodBearingBuilder) doesn't take
// this reader for one.
func (r *PlatformAgentReconciler) busStatefulSetSettled(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*appsv1.StatefulSet, bool, error) {
	sts := &appsv1.StatefulSet{}
	if err := r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil {
		return nil, false, client.IgnoreNotFound(err)
	}
	if owner := metav1.GetControllerOf(sts); owner == nil || owner.UID != agent.UID {
		return nil, false, nil
	}
	replicas := busServers(sts)
	// The count the CR records for the running bus, when it records one. A
	// CRD that predates status.busReplicas prunes it, and a2aNATSReplicas
	// would then answer its default for a new bus, not the running one; the
	// StatefulSet is the count then.
	want := replicas
	if recorded := agent.Status.BusReplicas; recorded == 1 || recorded == 3 {
		want = recorded
	}
	return sts, sts.Status.ObservedGeneration >= sts.Generation &&
		replicas == want &&
		sts.Status.Replicas == replicas &&
		sts.Status.ReadyReplicas == replicas &&
		sts.Status.UpdatedReplicas == replicas &&
		sts.Status.CurrentRevision == sts.Status.UpdateRevision, nil
}
