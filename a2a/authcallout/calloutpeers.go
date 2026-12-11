package authcallout

import (
	"context"
	"fmt"
	"log/slog"
	"sync"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
)

const (
	// CalloutWorkerKeyLabel and CalloutWorkerKeyLabelValue mark a callout pod
	// whose template was rendered for the worker key check. The operator sets
	// them on the pod template (a2aCalloutWorkerKeyLabel there); a contract
	// test in each module pins the pair.
	CalloutWorkerKeyLabel      = "kubeagents.x-k8s.io/a2a-callout-worker-key"
	CalloutWorkerKeyLabelValue = "v1"

	// calloutContainerName is the callout's container in its own pod, as the
	// operator renders it (buildA2ACalloutDeployment).
	calloutContainerName = "callout"

	// DefaultCalloutPeerListPeriod is how often a replica lists the callout's
	// pods. A replica sets or changes a worker's key only while every list
	// since before the worker container started showed current replicas
	// alone. Two lists of one series are at most twice this period apart
	// (calloutPeerMaxGapFactor).
	DefaultCalloutPeerListPeriod = 2 * time.Second

	// calloutPeerMaxGapFactor times the period is the longest gap between two
	// lists of one unbroken series. A longer gap (a stalled replica, an API
	// server that did not answer) starts a new series.
	calloutPeerMaxGapFactor = 2
)

// CalloutPeer is what a replica reads of one pod of the callout.
type CalloutPeer struct {
	Name string
	// HasLabel says the pod carries CalloutWorkerKeyLabel with its value.
	HasLabel bool
	// Image is the callout container's image string, as the pod spec has it.
	Image string
}

// CalloutPeerLister lists the callout's pods: every pod the Deployment's
// selector matches, a pod that is ending and a pending pod included.
type CalloutPeerLister interface {
	ListCalloutPeers(ctx context.Context) ([]CalloutPeer, error)
}

// CalloutPeers tells a replica since when every replica of the callout ran
// the worker key check. A replica asks it before it sets or changes a
// worker's key; a key that matches the record needs neither answer.
type CalloutPeers interface {
	// CurrentSince returns the start of the unbroken series of lists that
	// each showed current replicas alone. ok is false while there is no such
	// series, or its newest list is too old.
	CurrentSince() (since time.Time, ok bool)
	// CurrentNow lists the callout's pods once more, for one decision.
	CurrentNow(ctx context.Context) (bool, error)
}

// CalloutPeerWatch is the CalloutPeers of a running replica: it lists the
// callout's pods every period. No other component tells it anything, so a new
// replica, a restarted one and one whose lists stopped each start a new
// series by themselves.
type CalloutPeerWatch struct {
	lister CalloutPeerLister
	self   string
	period time.Duration
	now    func() time.Time

	// Log, when set, gets one line each time the reason changes for which no
	// worker key is set or changed: the pod that is not of this version, or
	// the list that failed. Nil logs nothing.
	Log *slog.Logger

	mu     sync.Mutex
	known  bool
	since  time.Time
	latest time.Time
	// logged is the reason of the last line that Log got, "" for a list that
	// showed current replicas alone.
	logged string
	// loggedOnce says that Log got a line at all, so the first clean list of
	// a replica is logged too.
	loggedOnce bool
}

// NewCalloutPeerWatch builds the watch for the replica whose pod is self.
func NewCalloutPeerWatch(lister CalloutPeerLister, self string, period time.Duration, now func() time.Time) (*CalloutPeerWatch, error) {
	if lister == nil {
		return nil, fmt.Errorf("the callout peer watch needs a lister")
	}
	if self == "" {
		return nil, fmt.Errorf("the callout peer watch needs this replica's pod name")
	}
	if period <= 0 {
		period = DefaultCalloutPeerListPeriod
	}
	if now == nil {
		now = time.Now
	}
	return &CalloutPeerWatch{lister: lister, self: self, period: period, now: now}, nil
}

// Run lists every period until ctx ends. A failed list ends the series; Log
// gets its reason, and the refusal it causes names it too.
func (w *CalloutPeerWatch) Run(ctx context.Context) {
	t := time.NewTicker(w.period)
	defer t.Stop()
	for {
		// One period for a list: a request with no answer must not hold the
		// loop, and a list that late ends the series in any case.
		listCtx, cancel := context.WithTimeout(ctx, w.period)
		_, _ = w.CurrentNow(listCtx)
		cancel()
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// CurrentNow implements CalloutPeers. A list that is not current, or that
// fails, ends the series; a current one extends it, or starts a new one when
// the list before it is too old.
func (w *CalloutPeerWatch) CurrentNow(ctx context.Context) (bool, error) {
	peers, err := w.lister.ListCalloutPeers(ctx)
	at := w.now()
	reason := ""
	if err != nil {
		reason = fmt.Sprintf("the list of this service's pods failed: %v", err)
	} else {
		reason = calloutPeersNotCurrent(peers, w.self)
	}
	current := reason == ""

	w.mu.Lock()
	defer w.mu.Unlock()
	switch {
	case !current:
		w.known = false
	case !w.known || at.Sub(w.latest) > w.maxGap():
		w.known, w.since, w.latest = true, at, at
	default:
		w.latest = at
	}
	w.logReason(reason)
	return current, err
}

// logReason writes one line when reason is not the reason of the last line.
// The caller holds w.mu.
func (w *CalloutPeerWatch) logReason(reason string) {
	if w.Log == nil || (w.loggedOnce && reason == w.logged) {
		return
	}
	w.logged, w.loggedOnce = reason, true
	if reason == "" {
		w.Log.Info("every pod of this service is of this version; a profile worker's key can be set for a worker container that starts from now on")
		return
	}
	w.Log.Warn("no profile worker key is set or changed now",
		"reason", reason,
		"step", "if a pod of an earlier version of this service is left, also one in the phase Failed or Succeeded, delete it")
}

// CurrentSince implements CalloutPeers.
func (w *CalloutPeerWatch) CurrentSince() (time.Time, bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if !w.known || w.now().Sub(w.latest) > w.maxGap() {
		return time.Time{}, false
	}
	return w.since, true
}

func (w *CalloutPeerWatch) maxGap() time.Duration {
	return calloutPeerMaxGapFactor * w.period
}

// calloutPeersCurrent says whether every pod in the list is a replica of this
// version: it carries the label, and its callout image is the image of self.
// Both conditions apply: the operator can render the label beside another
// image (its A2A_CALLOUT_IMAGE override), and one image name can move between
// builds. A list without self is not current: the selector did not match this
// replica.
func calloutPeersCurrent(peers []CalloutPeer, self string) bool {
	return calloutPeersNotCurrent(peers, self) == ""
}

// calloutPeersNotCurrent returns "" for a list that calloutPeersCurrent
// accepts, and for each other list the reason, with the name of the first pod
// that is not of this version.
func calloutPeersNotCurrent(peers []CalloutPeer, self string) string {
	var image string
	found := false
	for _, p := range peers {
		if p.Name == self {
			image, found = p.Image, true
			break
		}
	}
	if !found || image == "" {
		return fmt.Sprintf("this replica's pod %q is not in the list of this service's pods, or it has no %s container", self, calloutContainerName)
	}
	for _, p := range peers {
		if !p.HasLabel {
			return fmt.Sprintf("the pod %q does not carry the label %s=%s", p.Name, CalloutWorkerKeyLabel, CalloutWorkerKeyLabelValue)
		}
		if p.Image != image {
			return fmt.Sprintf("the pod %q has the image %q, and this replica has %q", p.Name, p.Image, image)
		}
	}
	return ""
}

// kubeCalloutPeerLister lists the callout's pods in its own namespace.
type kubeCalloutPeerLister struct {
	client    kubernetes.Interface
	namespace string
	selector  string
}

// NewKubeCalloutPeerLister lists the pods that selector matches in namespace.
// selector is the callout Deployment's own (the operator renders it into the
// replica's environment).
func NewKubeCalloutPeerLister(client kubernetes.Interface, namespace, selector string) (CalloutPeerLister, error) {
	if client == nil || namespace == "" || selector == "" {
		return nil, fmt.Errorf("the callout peer lister needs a client, a namespace and a selector")
	}
	return &kubeCalloutPeerLister{client: client, namespace: namespace, selector: selector}, nil
}

func (l *kubeCalloutPeerLister) ListCalloutPeers(ctx context.Context) ([]CalloutPeer, error) {
	// No resourceVersion: the read is the API server's newest, not a cache.
	list, err := l.client.CoreV1().Pods(l.namespace).List(ctx, metav1.ListOptions{LabelSelector: l.selector})
	if err != nil {
		return nil, fmt.Errorf("list the callout's pods: %w", err)
	}
	peers := make([]CalloutPeer, 0, len(list.Items))
	for i := range list.Items {
		peers = append(peers, calloutPeerOf(&list.Items[i]))
	}
	return peers, nil
}

func calloutPeerOf(pod *corev1.Pod) CalloutPeer {
	p := CalloutPeer{Name: pod.Name, HasLabel: pod.Labels[CalloutWorkerKeyLabel] == CalloutWorkerKeyLabelValue}
	for i := range pod.Spec.Containers {
		if pod.Spec.Containers[i].Name == calloutContainerName {
			p.Image = pod.Spec.Containers[i].Image
			break
		}
	}
	return p
}
